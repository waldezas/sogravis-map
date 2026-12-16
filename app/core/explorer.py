"""
Music Explorer
  1. Embeds every track with CLAP (GPU), cached so re-runs are fast
  2. Labels moods + vocals from Essentia tags when user_data/analysis/essentia_tags.json
     exists, otherwise falls back to CLAP zero-shot prompts
  3. Builds a 2D similarity map (UMAP, falls back to PCA)
  4. Writes user_data/maps/current/clap_ranked.csv and explorer.html (map + list +
     player). This tool never moves, renames, or deletes a track: it maps,
     it does not sort.

Run:   python -m app.core.explorer          embed + label, then write both results
       python -m app.core.explorer --check  validate the artifacts on disk (read-only)
Then open user_data/maps/current/explorer.html in Chrome / Edge.

Folders: maps/current/ = results only (safe to delete), cache/ = CLAP embeddings,
analysis/ = tagger evidence. Deleting cache/ costs time; deleting evidence costs
accuracy (the tool falls back to CLAP labels).
"""
import os, csv, json, re, sys
import shutil
import subprocess
import tempfile
import hashlib
import sqlite3
from inspect import signature
from pathlib import Path
import numpy as np
from dotenv import load_dotenv

# Track names contain accents (e.g. "Bublé"). A redirected console on Windows
# defaults to cp1252 and raises UnicodeEncodeError inside print(), which would
# abort the run - or worse, be swallowed by the embedding error handler.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ----------------------------- SETTINGS -----------------------------
from app.core.paths import PROJECT_ROOT
from app.core.user_paths import prepare_user_data, resolve_user_data

BASE_DIR = PROJECT_ROOT
USER_DATA = resolve_user_data(BASE_DIR)
ENV_PATH = USER_DATA / "config" / ".env"


def load_settings():
    """Read configuration; importing or checking never prepares user storage."""
    global MUSIC_DIR, CLIP_COUNT, MODEL_NAME, THRESH, VOICE_THRESH, MIN_RAW
    load_dotenv(ENV_PATH)
    music = os.getenv("MUSIC_DIR", "").strip()
    MUSIC_DIR = ""
    if music:
        path = BASE_DIR / Path(os.path.expandvars(music)).expanduser()
        try:
            MUSIC_DIR = str(path.resolve())
        except (OSError, RuntimeError):
            MUSIC_DIR = os.path.abspath(path)
    CLIP_COUNT = max(1, min(12, int(os.getenv("CLAP_CLIPS", "6"))))
    MODEL_NAME = ("laion/larger_clap_music_and_speech" if getattr(sys, "frozen", False) or os.environ.get("SOGRAVIS_SHARE_COPY") == "1" or os.environ.get("SOGRAVIS_ONLINE_FULL") == "1"
                  else os.getenv("CLAP_MODEL", "laion/larger_clap_music_and_speech").strip())
    THRESH = float(os.getenv("THRESH", "0.5"))
    VOICE_THRESH = float(os.getenv("VOCAL_THRESH", "0.5"))
    MIN_RAW = float(os.getenv("MIN_RAW", "0.08"))


def require_music_dir():
    if not MUSIC_DIR:
        raise SystemExit(
            f"MUSIC_DIR is not set. Edit {ENV_PATH} "
            "(see app/defaults/config.env.example) with:\n"
            "MUSIC_DIR=<absolute path to your music folder>"
        )


load_settings()

EXTS = {".mp3", ".wav", ".flac", ".m4a", ".ogg"}
SR = 48000
CLIP_SEC = 10          # CLAP's audio window is fixed; sample more clips instead

OUT_DIR = USER_DATA / "maps" / "current"       # results only; safe to delete
CACHE_DIR = USER_DATA / "cache"      # throwaway caches, rebuilt automatically
DATA_DIR = USER_DATA / "analysis"        # tagger evidence: an input, not an output
CACHE = CACHE_DIR / "embeddings.npz"
TAGS_JSON = DATA_DIR / "essentia_tags.json"
EXTRA_KEY = "EXTRA_MUSIC_DIRS"        # `;`-separated, like PATH
SOURCES_JSON = DATA_DIR / "extra_sources.json"   # legacy list; read only for upgrade
OUT_CSV = OUT_DIR / "clap_ranked.csv"
OUT_HTML = OUT_DIR / "explorer.html"
TEMPLATE = BASE_DIR / "app" / "frontend" / "templates" / "explorer.html"   # page shell; edit as HTML
LAYOUT_STATE = USER_DATA / "maps" / "coordinates" / "layout.json"
MOODS_PATH = USER_DATA / "config" / "moods.json"
MAP_BACKUP_DIR = USER_DATA / "maps" / "import-backups"

# Bumped whenever the cache layout changes. Schema 2 stores nanosecond mtimes
# and file sizes so a moved or renamed track can be recognised without
# re-embedding it. An older cache is rebuilt, never half-read.
CACHE_SCHEMA = 2

MAX_TAGS = 3

# Six moods = six CSV score columns = six legend chips. "Vocals" is a separate
# attribute, not a mood, because it is a filter (can I use lyrics?) not a feeling.
MOODS = [
    "Relaxing / Minimal",
    "Cheerful / Funny",
    "Emotional / Sad",
    "Upbeat / Active",
    "Epic / Cinematic / Synth",
    "Christmas / Special",
]
CHRISTMAS_MOOD = MOODS[-1]   # the one mood that comes from the file name, not audio

# ------------------------- LABEL MAPPING SETTINGS -------------------------
# This tool maps, it does not sort: nothing here can walk, rename, create, or
# delete anything inside MUSIC_DIR.

# Essentia moodtheme label -> mood, with how strongly the label votes.
# A mood's raw score is the strongest weighted label it finds, so one confident
# label is not diluted by ten weak ones. Use-case labels that describe where a
# track could be used (`film`, `movie`) are left out of every mood: on the real
# library they fire on ordinary pop and made "Epic" a dumping ground. They are
# still visible per track in the `essentia_mood` CSV column.
MOOD_LABELS = {
    "Relaxing / Minimal": {
        "calm": 1.0, "relaxing": 1.0, "meditative": 1.0, "soundscape": 0.9,
        "soft": 0.8, "dream": 0.8, "nature": 0.7, "slow": 0.6,
        "background": 0.5, "space": 0.5, "melodic": 0.4,
        "documentary": 0.4, "love": 0.3, "romantic": 0.3, "travel": 0.3,
    },
    "Cheerful / Funny": {
        "happy": 1.0, "funny": 1.0, "fun": 0.9, "children": 0.8,
        "positive": 0.7, "uplifting": 0.7, "upbeat": 0.5,
        "summer": 0.6, "groovy": 0.4, "cool": 0.4, "hopeful": 0.5,
        "advertising": 0.4, "commercial": 0.5, "retro": 0.4, "travel": 0.4,
    },
    "Emotional / Sad": {
        "sad": 1.0, "emotional": 1.0, "melancholic": 1.0,
        "drama": 0.8, "dramatic": 0.8, "ballad": 0.8, "romantic": 0.7,
        "deep": 0.6, "love": 0.6, "hopeful": 0.5, "inspiring": 0.5,
        "soft": 0.5, "slow": 0.4, "sexy": 0.4, "dark": 0.4,
        "melodic": 0.3,
    },
    "Upbeat / Active": {
        "energetic": 1.0, "upbeat": 1.0, "fast": 0.9, "party": 0.9,
        "sport": 0.8, "groovy": 0.7, "action": 0.7, "motivational": 0.7,
        "cool": 0.5, "positive": 0.6, "commercial": 0.4, "summer": 0.4,
        "retro": 0.3, "sexy": 0.3, "advertising": 0.4, "game": 0.4,
        "corporate": 0.4,
    },
    "Epic / Cinematic / Synth": {
        "epic": 1.0, "trailer": 1.0, "powerful": 0.9, "adventure": 0.9,
        "dramatic": 0.8, "heavy": 0.7, "inspiring": 0.6, "dark": 0.6,
        "space": 0.6, "motivational": 0.4, "uplifting": 0.4, "action": 0.3,
    },
    "Christmas / Special": {
        "christmas": 1.0, "holiday": 0.9,
    },
}

# The audio model does not recognise Christmas (0.031-0.041 on real Christmas
# songs, median 0.042 - see knowledge/lessons.md). File names are the reliable
# signal, so a keyword hit gates the Christmas tag and places it first; the
# audio score columns are left untouched. Bare "santa" is excluded: it matched
# "Santa Maria del Camino", a non-Christmas track.
CHRISTMAS_KEYWORDS = (
    "christmas", "xmas", "x-mas", "noel", "nöel", "holiday", "jingle",
    "santa claus", "santa baby", "santa's", "silent night", "feliz navidad",
)
# Genre words that may appear in the track NAME. This is a hint for the human
# reading the table, never a classification: the audio genre is the evidence and
# is never overridden. The folder is deliberately ignored - the library's folders
# are already named after moods, so a folder name would be circular evidence.
FILENAME_GENRES = {
    "ambient": "Ambient",
    "blues": "Blues",
    "bossa nova": "Bossa nova",
    "breakbeat": "Breakbeat",
    "celtic": "Celtic",
    "cinematic": "Cinematic",
    "classical": "Classical",
    "country": "Country",
    "disco": "Disco",
    "drum & bass": "Drum and bass",
    "drum and bass": "Drum and bass",
    "dnb": "Drum and bass",
    "dubstep": "Dubstep",
    "edm": "EDM",
    "electronic": "Electronic",
    "flamenco": "Flamenco",
    "folk": "Folk",
    "funk": "Funk",
    "gospel": "Gospel",
    "hip hop": "Hip hop",
    "hip-hop": "Hip hop",
    "house": "House",
    "jazz": "Jazz",
    "latin": "Latin",
    "lo-fi": "Lo-fi",
    "lofi": "Lo-fi",
    "march": "March",
    "metal": "Metal",
    "new age": "New age",
    "opera": "Opera",
    "orchestral": "Orchestral",
    "pop": "Pop",
    "punk": "Punk",
    "r&b": "R&B",
    "rap": "Hip hop",
    "reggae": "Reggae",
    "rnb": "R&B",
    "rock": "Rock",
    "salsa": "Salsa",
    "samba": "Samba",
    "ska": "Ska",
    "soul": "Soul",
    "swing": "Swing",
    "tango": "Tango",
    "techno": "Techno",
    "trance": "Trance",
    "trap": "Trap",
    "waltz": "Waltz",
}

# Whole tokens only: "pop" must not fire inside "popular", "rock" not inside
# "rocket". Longest phrase first, so "drum and bass" beats a shorter overlap.
_FILENAME_GENRE_PATTERNS = [
    (phrase, re.compile(r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])"))
    for phrase in sorted(FILENAME_GENRES, key=lambda p: (-len(p), p))
]


def filename_genre(path):
    """Genre stated by the track NAME (never its folder), or "" when silent."""
    stem = os.path.splitext(os.path.basename(path))[0].lower()
    for phrase, pattern in _FILENAME_GENRE_PATTERNS:
        if pattern.search(stem):
            return FILENAME_GENRES[phrase]
    return ""



# CLAP fallback: used only when user_data/analysis/essentia_tags.json is absent.
MOOD_PROMPTS = {
    "Relaxing / Minimal": "calm relaxing ambient music, minimal and meditative",
    "Cheerful / Funny": "cheerful happy funny playful music",
    "Emotional / Sad": "emotional sad melancholic music",
    "Upbeat / Active": "upbeat energetic dance music",
    "Epic / Cinematic / Synth": "epic cinematic orchestral soundtrack, synth",
    "Christmas / Special": "christmas holiday jingle music",
}
VOCAL_PROMPT = "a song with singing and lyrics"
INSTR_PROMPT = "an instrumental track with no singing"

PALETTE = ["#4e79a7", "#f28e2b", "#e15759", "#76b7b2",
           "#59a14f", "#edc948", "#b07aa1", "#ff9da7",
           "#9c755f", "#bab0ac", "#86bcb6", "#d37295"]


# ----------------------------- EMBEDDING -----------------------------
def scan_library(base=None):
    """Every audio file under MUSIC_DIR, recursively, at any depth.

    `os.walk` does not follow directory links by default, so a junction inside
    the library cannot make the scan loop. Only the extension is filtered: no
    folder is skipped by name, because a folder name must never decide what a
    track is. `base` exists for tests; the tool always uses MUSIC_DIR.
    """
    base = base or MUSIC_DIR
    files = []
    for root, _, fnames in os.walk(base):
        for name in fnames:
            if os.path.splitext(name)[1].lower() in EXTS:
                files.append(os.path.join(root, name))
    return files


def inspect(path):
    """(size, mtime_ns) for one file, or (None, None) if it vanished."""
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    return st.st_size, st.st_mtime_ns


def inside(path, root):
    """True when `path` is `root` or below it; case and separator insensitive."""
    a = os.path.normcase(os.path.abspath(str(path)))
    b = os.path.normcase(os.path.abspath(str(root)))
    try:
        return os.path.commonpath([a, b]) == b
    except ValueError:
        return False


def read_env_value(key, env_path=None):
    """One key from `.env`, or None when the key is not there.

    python-dotenv loads the file at import; this reader is for what changes
    during a run (the map writes `MUSIC_DIR` and `EXTRA_MUSIC_DIRS`). Quotes are
    stripped and `#` comment lines are ignored, like dotenv does.
    """
    p = Path(env_path) if env_path else ENV_PATH
    try:
        text = p.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() == key:
            return v.strip().strip('"').strip("'")
    return None


def parse_extra_dirs(value):
    """`;`-separated folder list -> non-empty strings."""
    out = []
    for item in (value or "").split(";"):
        item = item.strip().strip('"').strip("'")
        if item:
            out.append(item)
    return out


def write_env_key(key, value, env_path=None):
    """Set one key in `.env` and keep every other line.

    Atomic (temp + replace), keeps the file's own line endings, and replaces a
    duplicated key with a single line. Commented examples (`#MUSIC_DIR=...`) are
    left alone.
    """
    path = Path(env_path) if env_path else ENV_PATH
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    newline = "\r\n" if "\r\n" in text else "\n"
    wanted = f"{key}={value}"
    out, placed = [], False
    for line in text.splitlines():
        if "=" in line and line.split("=", 1)[0].strip() == key:
            if not placed:
                out.append(wanted)
                placed = True
            continue
        out.append(line)
    if not placed:
        out.append(wanted)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(newline.join(out) + newline, encoding="utf-8")
    os.replace(tmp, path)
    return value


def legacy_extra_sources(quiet=False):
    """Folders from the old `data/extra_sources.json`, before `.env` held them.

    Read-only on purpose: a load must never write. The first Add/Remove in the
    map writes `EXTRA_MUSIC_DIRS`, after which this file is ignored.
    """
    if not SOURCES_JSON.exists():
        return []
    try:
        data = json.loads(SOURCES_JSON.read_text(encoding="utf-8"))
    except Exception as e:
        if not quiet:
            print(f"Ignoring {SOURCES_JSON.name} ({e}).")
        return []
    raw = data.get("folders") if isinstance(data, dict) else data
    if not isinstance(raw, list):
        return []
    if not quiet:
        print("Extra folders came from data/extra_sources.json; add or remove one "
              "in the map to store the list in .env.")
    return [x for x in raw if isinstance(x, str) and x.strip()]


def load_extra_sources(path=None, music_dir=None, quiet=False):
    """Folders the user added from the map, outside MUSIC_DIR.

    The list lives in `.env` (`EXTRA_MUSIC_DIRS`, semicolon-separated) beside
    `MUSIC_DIR`; missing, malformed, non-existent, duplicated, nested, or
    library-overlapping entries are dropped with a printed reason, so a broken
    config never stops a run.
    """
    def say(message):
        if not quiet:
            print(message)

    p = Path(path) if path else ENV_PATH
    root = music_dir or MUSIC_DIR
    value = read_env_value(EXTRA_KEY, p)
    if value is None and path is None:
        # Upgrade path only: an old list is used until the map writes .env.
        raw = legacy_extra_sources(quiet)
    else:
        raw = parse_extra_dirs(value)
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            real = str(Path(item).expanduser().resolve())
        except (OSError, ValueError):
            continue
        if not os.path.isdir(real):
            say(f"Extra folder missing, skipped: {real}")
            continue
        if inside(real, root):
            say(f"Extra folder is already inside MUSIC_DIR, skipped: {real}")
            continue
        if inside(root, real):
            say(f"Extra folder contains MUSIC_DIR, skipped: {real}")
            continue
        key = os.path.normcase(real)
        if key in seen:
            continue
        if any(inside(real, kept) or inside(kept, real) for kept in out):
            say(f"Extra folder overlaps another extra folder, skipped: {real}")
            continue
        seen.add(key)
        out.append(real)
    return out


def save_extra_sources(folders, path=None):
    """Store the extra folder list in `.env`; returns the resolved list."""
    folders = [str(Path(f).expanduser().resolve()) for f in folders]
    write_env_key(EXTRA_KEY, ";".join(folders), env_path=path)
    return folders


def write_env_music_dir(folder, env_path=None):
    """Point `MUSIC_DIR` at `folder` in .env, leaving other keys untouched.

    `.env` is configuration, not the library: this rewrites one line and keeps
    every other setting. Atomic (temp + replace), and it keeps the file's own
    line endings. The value stays unquoted, which is how the file is written by
    hand and how python-dotenv reads a Windows path with spaces.
    """
    folder = str(Path(folder).expanduser().resolve())
    write_env_key("MUSIC_DIR", folder, env_path)
    return folder


def library_roots(extra=None):
    """[(folder, label)] — MUSIC_DIR first, then every registered extra folder."""
    label = os.path.basename(MUSIC_DIR.rstrip("\\/")) or MUSIC_DIR
    roots = [(MUSIC_DIR, label)]
    for folder in (load_extra_sources() if extra is None else extra):
        roots.append((folder, os.path.basename(folder.rstrip("\\/")) or folder))
    return roots


def folder_for(path, roots=None):
    """CSV `folder`: the first segment below the root that owns the file."""
    for root, label in (roots if roots is not None else library_roots()):
        if inside(path, root):
            rel = os.path.relpath(os.path.dirname(path), root)
            seg = rel.split(os.sep)[0]
            return label if seg == "." else seg
    return os.path.basename(os.path.dirname(path))


def evidence_key(path, base=None):
    """Tagger key: relative to MUSIC_DIR inside it, absolute path outside it."""
    base = base or MUSIC_DIR
    if inside(path, base):
        return os.path.relpath(path, base).replace(os.sep, "/")
    return str(path).replace(os.sep, "/")


def load_cache():
    """{abs_path: (mtime_ns, size, embedding)}; {} when absent or stale."""
    if not os.path.exists(CACHE):
        return {}
    try:
        d = np.load(CACHE, allow_pickle=False)
        expected = {
            "model": MODEL_NAME,
            "sr": SR,
            "clip_sec": CLIP_SEC,
            "clip_count": CLIP_COUNT,
        }
        for key, value in expected.items():
            if key not in d.files:
                print(f"Cache has no {key}; rebuilding.")
                return {}
            cached = d[key].item()
            if cached != value:
                print(f"Cache {key} changed ({cached!r} -> {value!r}); rebuilding.")
                return {}
        paths = [str(p) for p in d["paths"]]
        embs = d["embs"]
        schema = int(d["schema"].item()) if "schema" in d.files else 1
        if schema == CACHE_SCHEMA:
            return {p: (int(m), int(s), e)
                    for p, m, s, e in zip(paths, d["mtimes"], d["sizes"], embs)}
        if schema == 1:
            # One-time migration, so upgrading does not re-embed the library.
            # Schema 1 stored only float seconds, so the size is read from disk
            # and an unchanged file is recognised by its mtime. A file that has
            # moved or vanished drops out here and is re-embedded once.
            old = list(zip(paths, d["mtimes"], embs))
            migrated = {}
            for p, mtime, emb in old:
                size, mtime_ns = inspect(p)
                if size is None or abs(float(mtime) - mtime_ns / 1e9) > 1e-5:
                    continue
                migrated[p] = (mtime_ns, size, emb)
            print(f"Cache schema 1 -> {CACHE_SCHEMA}: kept {len(migrated)}/{len(old)} embeddings.")
            return migrated
        print(f"Cache schema {schema} is unknown; rebuilding.")
    except Exception as e:
        print("Cache unreadable, starting fresh:", e)
    return {}


def save_cache(paths, embs):
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    stats = [os.stat(p) for p in paths]
    # Temp + replace, because a scan can be stopped at any moment. A stop in
    # the middle of `np.savez` would otherwise leave a truncated archive; the
    # reader treats that as unreadable and re-embeds all 251 tracks.
    tmp = CACHE.with_name(CACHE.stem + ".tmp.npz")
    np.savez(
        tmp,
        paths=np.array(paths),
        mtimes=np.array([s.st_mtime_ns for s in stats], dtype=np.int64),
        sizes=np.array([s.st_size for s in stats], dtype=np.int64),
        embs=np.stack(embs),
        model=np.array(MODEL_NAME),
        sr=np.array(SR),
        clip_sec=np.array(CLIP_SEC),
        clip_count=np.array(CLIP_COUNT),
        schema=np.array(CACHE_SCHEMA),
    )
    os.replace(tmp, CACHE)


def _unique_pairs(gone, pending, key_old, key_new):
    """One-to-one matches only: a key repeated on either side is ambiguous."""
    by_old, by_new = {}, {}
    for p in gone:
        by_old.setdefault(key_old(p), []).append(p)
    for p in pending:
        by_new.setdefault(key_new(p), []).append(p)
    return [(olds[0], by_new[k][0]) for k, olds in by_old.items()
            if len(olds) == 1 and len(by_new.get(k, ())) == 1]


def reconcile(cache, current):
    """Reuse cached embeddings for tracks that moved or were renamed.

    `cache` is {abs_path: (mtime_ns, size, emb)} from the previous run;
    `current` is [(abs_path, size, mtime_ns)] from this run's scan.

    Matching is deliberately conservative, because a wrong match silently
    labels one track with another track's audio:

      1. Same absolute path - always kept.
      2. Moved: unique `(lowercase file name, size)` on both sides, so a track
         dragged into another folder (at any depth) keeps its embedding.
      3. Renamed: unique `(size, mtime_ns)` on both sides, so a rename in place
         keeps it too. This pass also resolves a same-name, same-size pair
         whose mtimes differ, because the fingerprint then identifies each
         file exactly.
      4. Only when both fingerprints are ambiguous (for example two identical
         copies) is nothing matched: those tracks become "new" and the old
         entries are reported "removed". Never guessed.

    Returns (remapped, stats, relocations) where relocations is [(old, new)]
    so the tagger evidence can follow the same moves.
    """
    now = {p: (mtime_ns, size) for p, size, mtime_ns in current}
    remapped = {}
    gone = []
    for path, entry in cache.items():
        if path in now:
            remapped[path] = entry
        else:
            gone.append(path)
    pending = [p for p in now if p not in remapped]
    relocations = []
    stats = {"moved": 0, "renamed": 0, "removed": 0, "new": 0}

    passes = (
        ("moved",
         lambda p: (os.path.basename(p).lower(), cache[p][1]),
         lambda p: (os.path.basename(p).lower(), now[p][1])),
        ("renamed",
         lambda p: (cache[p][1], cache[p][0]),
         lambda p: (now[p][1], now[p][0])),
    )
    for label, key_old, key_new in passes:
        for old, new in _unique_pairs(gone, pending, key_old, key_new):
            remapped[new] = cache[old]
            relocations.append((old, new))
            gone.remove(old)
            pending.remove(new)
            stats[label] += 1
    stats["removed"] = len(gone)
    stats["new"] = len(pending)
    return remapped, stats, relocations


def rekey_evidence(relocations, base=None, tags_path=None):
    """Move Essentia evidence to the tracks' new relative paths.

    Keeps the WSL tagger's "already tagged" check correct after a move or
    rename. Atomic (`os.replace`), with a single `.bak` of the original. Never
    overwrites evidence that already exists for the new key. Returns the number
    of records moved.
    """
    path = Path(tags_path) if tags_path else TAGS_JSON
    base = base or MUSIC_DIR
    if not relocations or not path.exists():
        return 0
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        tracks = data["tracks"]
    except Exception:
        return 0

    moved = 0
    for old_abs, new_abs in relocations:
        old_key = evidence_key(old_abs, base)
        new_key = evidence_key(new_abs, base)
        if old_key == new_key or old_key not in tracks or new_key in tracks:
            continue
        tracks[new_key] = tracks.pop(old_key)
        moved += 1
    if not moved:
        return 0

    backup = path.with_name(path.name + ".bak")
    if not backup.exists():
        shutil.copy2(path, backup)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)
    return moved


def ffmpeg_executable():
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).parent / "bin" / "ffmpeg.exe"
        return str(exe) if exe.is_file() else None
    if any(os.environ.get(key) == "1" for key in ("SOGRAVIS_SHARE_COPY", "SOGRAVIS_ONLINE_FULL")):
        exe = USER_DATA / "runtime" / "ffmpeg" / "ffmpeg.exe"
        return str(exe) if exe.is_file() else None
    return shutil.which("ffmpeg")


def _decode_to_wav(path):
    """Decode audio libsndfile cannot read (m4a/aac/wma) through ffmpeg.

    librosa opens only what libsndfile opens, so an .m4a dropped into the
    library is skipped with "Format not recognised" and its track never reaches
    the CSV. ffmpeg is a normal part of a video workflow, so use it as a
    fallback: mono, at the model's sample rate. Returns a temp wav path, or ""
    when ffmpeg is missing or cannot decode the file.
    """
    exe = ffmpeg_executable()
    if not exe:
        return ""
    fd, name = tempfile.mkstemp(prefix="clap_dec_", suffix=".wav")
    os.close(fd)
    try:
        done = subprocess.run(
            [exe, "-nostdin", "-v", "error", "-y", "-i", str(path),
             "-vn", "-ac", "1", "-ar", str(SR), "-f", "wav", name],
            capture_output=True, text=True, timeout=600)
        if done.returncode == 0 and os.path.getsize(name) > 1024:
            return name
    except Exception:
        pass
    try:
        os.unlink(name)
    except OSError:
        pass
    return ""


def embed_all(files, prompts, cache=None, *, force_analysis=False):
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(CACHE_DIR / "clap-history.sqlite")
    try:
        with db:
            db.execute("CREATE TABLE IF NOT EXISTS vectors (config TEXT, hash TEXT, vector BLOB, PRIMARY KEY(config,hash))")
            db.execute("CREATE TABLE IF NOT EXISTS files (path TEXT PRIMARY KEY, size INTEGER, stamp INTEGER, hash TEXT)")
            db.execute("CREATE TABLE IF NOT EXISTS prompts (config TEXT PRIMARY KEY, matrix BLOB)")
            if force_analysis:
                for table in ("vectors", "files", "prompts"):
                    db.execute("DELETE FROM " + table)
                cache = {}
            return _embed_with_history(files, prompts, cache, db)
    finally:
        db.close()


def _embed_with_history(files, prompts, cache, db):
    config = json.dumps([CACHE_SCHEMA, MODEL_NAME, SR, CLIP_SEC, CLIP_COUNT])
    prompt_key = json.dumps([config, prompts])
    cache = load_cache() if cache is None else cache
    hashes = {}
    for path in files:
        size, stamp = inspect(path)
        if size is None:
            continue
        row = db.execute("SELECT hash FROM files WHERE path=? AND size=? AND stamp=?",
                         (path, size, stamp)).fetchone()
        if row:
            digest = row[0]
        else:
            try:
                with open(path, "rb") as f:
                    digest = hashlib.file_digest(f, "sha256").hexdigest()
            except OSError:
                continue
            db.execute("INSERT OR REPLACE INTO files VALUES(?,?,?,?)", (path, size, stamp, digest))
        hashes[path] = digest
        entry = cache.get(path)
        if entry is not None and entry[:2] == (stamp, size):
            continue
        row = db.execute("SELECT vector FROM vectors WHERE config=? AND hash=?", (config, digest)).fetchone()
        if row:
            cache[path] = (stamp, size, np.frombuffer(row[0], dtype=np.float32))
    row = db.execute("SELECT matrix FROM prompts WHERE config=?", (prompt_key,)).fetchone()
    if row and all(p in hashes and p in cache and
                   cache[p][:2] == tuple(reversed(inspect(p))) for p in files):
        embs = np.stack([cache[p][2] for p in files]).astype(np.float32)
        save_cache(files, embs)
        print(f"Embedded 0 new tracks, {len(files)} from cache")
        return files, embs, np.frombuffer(row[0], dtype=np.float32).reshape(len(prompts), -1), set()
    paths, embs, text_emb, added = _compute_embeddings(files, prompts, cache)
    for path, emb in zip(paths, embs):
        if path in hashes:
            db.execute("INSERT OR IGNORE INTO vectors VALUES(?,?,?)",
                       (config, hashes[path], emb.astype(np.float32).tobytes()))
    db.execute("INSERT OR REPLACE INTO prompts VALUES(?,?)",
               (prompt_key, text_emb.astype(np.float32).tobytes()))
    return paths, embs, text_emb, added


def _inference_device(torch):
    if torch.cuda.is_available():
        try:
            # A visible driver does not guarantee this wheel has kernels for the device.
            probe = torch.ones(1, device="cuda").add_(1).item()
            if probe == 2:
                return "cuda"
        except (RuntimeError, OSError) as exc:
            print(f"CUDA is unavailable for this GPU; using CPU: {exc}")
    return "cpu"


def _compute_embeddings(files, prompts, cache, *, write_cache=True):
    import torch, librosa
    from transformers import ClapModel, ClapProcessor

    device = _inference_device(torch)
    print("Using:", device)
    print(f"Model: {MODEL_NAME} | {CLIP_COUNT} x {CLIP_SEC}s clips per track")
    if getattr(sys, "frozen", False) or os.environ.get("SOGRAVIS_SHARE_COPY") == "1" or os.environ.get("SOGRAVIS_ONLINE_FULL") == "1":
        model_path = (Path(sys.executable).parent / "models" / "clap"
                      if getattr(sys, "frozen", False)
                      else USER_DATA / "runtime" / "models" / "clap")
        if not model_path.is_dir():
            raise RuntimeError(f"Bundled CLAP model is missing: {model_path}")
        model = ClapModel.from_pretrained(str(model_path), local_files_only=True,
                                          use_safetensors=True).to(device).eval()
        processor = ClapProcessor.from_pretrained(str(model_path), local_files_only=True)
    else:
        model = ClapModel.from_pretrained(MODEL_NAME).to(device).eval()
        processor = ClapProcessor.from_pretrained(MODEL_NAME)
    proj_dim = model.config.projection_dim

    def to_tensor(x, projection):
        if not isinstance(x, torch.Tensor):
            x = x.pooler_output if getattr(x, "pooler_output", None) is not None else x[0]
        if x.shape[-1] != proj_dim:
            x = projection(x)
        return x

    def norm(x):
        return x / x.norm(dim=-1, keepdim=True)

    with torch.no_grad():
        t = processor(text=prompts, return_tensors="pt", padding=True).to(device)
        text_emb = norm(to_tensor(model.get_text_features(**t), model.text_projection))
    text_emb = text_emb.cpu().numpy()

    # Transformers 4.x can accept the wrong spelling via **kwargs and then
    # raise ValueError for missing audio. Choose the keyword before the call.
    audio_key = "audios" if "audios" in signature(processor.__call__).parameters else "audio"

    def clips_for(src):
        dur = librosa.get_duration(path=src)
        if dur <= 0:
            return [], dur
        if dur <= CLIP_SEC:
            starts = [0.0]
        else:
            # Spread clips across the track instead of only sampling its middle.
            fracs = np.linspace(0.08, 0.92, CLIP_COUNT)
            starts = [max(0.0, min(dur * f - CLIP_SEC / 2, dur - CLIP_SEC)) for f in fracs]
            starts = sorted({round(s, 3) for s in starts})
        clips = []
        for start in starts:
            y, _ = librosa.load(src, sr=SR, mono=True, offset=start, duration=CLIP_SEC)
            if len(y) >= SR // 2:      # keep clips of at least 0.5 s
                clips.append(y)
        return clips, dur

    def load_clips(path):
        try:
            return clips_for(path)
        except Exception:
            # libsndfile has no AAC/m4a decoder. Ask ffmpeg for a wav copy; if
            # that is unavailable the original error is the useful one.
            wav = _decode_to_wav(path)
            if not wav:
                raise
            try:
                print(f"Decoded with ffmpeg: {os.path.basename(path)}")
                return clips_for(wav)
            finally:
                try:
                    os.unlink(wav)
                except OSError:
                    pass

    if cache is None:
        cache = load_cache()
    paths, embs, new, added = [], [], 0, set()
    for i, path in enumerate(files, 1):
        size, mtime_ns = inspect(path)
        c = cache.get(path)
        if c is not None and size is not None and c[0] == mtime_ns and c[1] == size:
            paths.append(path)
            embs.append(c[2])
            continue
        try:
            clips, duration = load_clips(path)
            if not clips:
                continue
            with torch.no_grad():
                inp = processor(**{audio_key: clips}, sampling_rate=SR, return_tensors="pt")
                inp = {k: v.to(device) for k, v in inp.items()}
                emb = norm(to_tensor(model.get_audio_features(**inp), model.audio_projection))
                emb = norm(emb.mean(dim=0, keepdim=True))
            paths.append(path)
            embs.append(emb[0].cpu().numpy())
            added.add(path)
            new += 1
        except Exception as e:
            print("Skipped:", path, e)
            if not ffmpeg_executable():
                print("  (install ffmpeg or convert it to mp3/wav to include this file)")
            continue
        minutes, seconds = divmod(int(duration), 60)
        hours, minutes = divmod(minutes, 60)
        print(f"[{i}/{len(files)}] {os.path.basename(path)} ({hours:02d}:{minutes:02d}:{seconds:02d}) [{len(clips)} clips analyzed]")
        if write_cache and new and new % 50 == 0:
            save_cache(paths, embs)          # periodic save for big libraries
    if not embs:
        print("No usable audio clips found; nothing to embed.")
        return [], np.zeros((0, 0), dtype=np.float32), text_emb, set()
    if write_cache:
        save_cache(paths, embs)
    print(f"Embedded {new} new tracks, {len(paths) - new} from cache")
    return paths, np.stack(embs).astype(np.float32), text_emb, added


# ----------------------------- ANALYSIS -----------------------------
def essentia_required():
    """Online full and installed releases explicitly marked by their manifest are strict."""
    if not getattr(sys, "frozen", False) and os.environ.get("SOGRAVIS_ONLINE_FULL") == "1":
        return True
    if not getattr(sys, "frozen", False):
        return False
    try:
        manifest = json.loads((Path(sys.executable).resolve().parent /
                               "release-manifest.json").read_text(encoding="utf-8"))
        return isinstance(manifest, dict) and manifest.get("essentia_required") is True
    except (OSError, ValueError):
        return False


def essentia_setup_hint():
    setup = ("Start-Sogravis.bat" if os.environ.get("SOGRAVIS_ONLINE_FULL") == "1"
             else "Finish Sogravis Map Setup")
    return f"Run {setup}, then retry the map operation."


ESSENTIA_SETUP_ERROR = "ERROR: Essentia evidence is missing or incomplete. " + essentia_setup_hint()


def require_essentia_evidence(paths, evidence, meta):
    """Require current exact-path evidence; never publish a mixed strict map."""
    if not isinstance(meta, dict) or meta.get("partial"):
        raise SystemExit(ESSENTIA_SETUP_ERROR)
    for path in paths:
        rec = evidence.get(evidence_key(path, MUSIC_DIR))
        size, stamp = inspect(path)
        if (size is None or not isinstance(rec, dict) or rec.get("size") != size
                or type(rec.get("mtime")) not in (int, float)
                or not abs(rec["mtime"] - stamp / 1e9) < 1e-5):
            raise SystemExit(ESSENTIA_SETUP_ERROR)


def load_essentia(quiet=False):
    """Read the tagger sidecar. Returns ({rel_path: record}, meta) or ({}, {})."""
    def report(message):
        if not quiet:
            print(message)

    if not TAGS_JSON.exists():
        return {}, {}
    try:
        data = json.loads(TAGS_JSON.read_text(encoding="utf-8"))
    except Exception as e:
        report(f"Could not read {TAGS_JSON.name} ({e}); using CLAP labels instead.")
        return {}, {}
    if not isinstance(data, dict):
        report(f"{TAGS_JSON.name} is not a JSON object; using CLAP labels instead.")
        return {}, {}
    tracks = data.get("tracks") or {}
    meta = data.get("meta") or {}
    if not isinstance(tracks, dict):
        report(f"{TAGS_JSON.name} has invalid tracks; using CLAP labels instead.")
        return {}, {}
    if not tracks:
        report(f"{TAGS_JSON.name} has no tracks; using CLAP labels instead.")
        return {}, {}
    return tracks, meta


def project(E):
    n = len(E)
    if n < 2:
        return np.zeros((n, 2))
    try:
        import umap
        r = umap.UMAP(n_components=2, metric="cosine", n_neighbors=max(2, min(15, n - 1)),
                      min_dist=0.3, random_state=42)
        return r.fit_transform(E)
    except Exception as e:
        print("UMAP not available, using PCA instead:", e)
        X = E - E.mean(0)
        _, _, Vt = np.linalg.svd(X, full_matrices=False)
        return X @ Vt[:2].T


def mood_vector(record):
    """Weighted-max label scores -> one raw score per mood."""
    probs = record.get("moodtheme") or {}
    return [max((probs.get(label, 0.0) * w for label, w in group.items()), default=0.0)
            for group in MOOD_LABELS.values()]


def has_christmas_keyword(path):
    text = os.path.basename(path).lower()
    return any(k in text for k in CHRISTMAS_KEYWORDS)


def choose_tags(z_row, raw_row, names, christmas_keyword=False):
    """Ordered mood tags for one track: 1-3 entries, best first.

    Pure on purpose (chunk 10): the tag rules are the part that can silently
    change labels, so they are testable without a model, a cache, or audio.

    Rules (SPEC criterion 4):
      * `Christmas / Special` is a file-name fact, not an audio score. When the
        keyword hits it leads, is exempt from both thresholds, and its audio
        scores are left untouched, so `cos:Christmas` stays honest.
      * Any other mood is added only when it clears BOTH the library-relative
        `THRESH` and the absolute `MIN_RAW`, so a flat label cannot ride z-noise.
      * A track is always placed: when nothing clears the bars, the highest-z
        allowed mood becomes the tag. There is no "Uncertain" bucket.
    """
    return select_moods(z_row, raw_row, names,
                        {CHRISTMAS_MOOD} if christmas_keyword else set(), {CHRISTMAS_MOOD})


def select_moods(z_row, raw_row, names, pinned, keyword_only, allow_weak=True):
    order = np.argsort(-np.asarray(z_row, dtype=np.float64))
    picks = [n for n in names if n in pinned][:MAX_TAGS]
    for j in order:
        if len(picks) >= MAX_TAGS:
            break
        name = names[j]
        if name in keyword_only or name in picks:
            continue
        if z_row[j] >= THRESH and raw_row[j] >= MIN_RAW:
            picks.append(name)
    if not picks:
        others = [names[j] for j in order if names[j] not in keyword_only
                  and (allow_weak or raw_row[j] > 0)]
        if not others and allow_weak:
            raise ValueError("choose_tags needs at least one non-Christmas mood")
        picks = others[:1] or ["Ungrouped"]
    return picks[:MAX_TAGS]


def anchored_layout(paths, E, anchors):
    """Retain old points; place new audio inside a local neighbourhood of old points."""
    import hashlib
    old = [i for i,p in enumerate(paths) if p in anchors]
    if not old:
        xy = project(E)
        span = np.ptp(xy, axis=0)
        return (xy - xy.min(0)) / np.where(span == 0, 1, span)
    if len(old) == 1:
        xy = project(E)
        anchor = old[0]
        center = xy[anchor].copy()
        target = np.asarray(anchors[paths[anchor]], dtype=float)
        for axis in range(2):
            below = center[axis] - xy[:, axis].min()
            above = xy[:, axis].max() - center[axis]
            positive = min(target[axis] / below if below > 0 else np.inf,
                           (1 - target[axis]) / above if above > 0 else np.inf)
            negative = min(target[axis] / above if above > 0 else np.inf,
                           (1 - target[axis]) / below if below > 0 else np.inf)
            sign, scale = (1, positive) if positive >= negative else (-1, negative)
            xy[:, axis] = ((xy[:, axis] - center[axis]) * sign * scale
                           + target[axis]) if np.isfinite(scale) else target[axis]
        xy[anchor] = target
        return np.clip(xy, 0, 1)
    xy = np.empty((len(paths), 2))
    xy[old] = [anchors[paths[i]] for i in old]
    vectors = E[old]
    vectors = vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), 1e-12)
    old_xy = xy[old]
    lo, hi = old_xy.min(0), old_xy.max(0)
    for i,p in enumerate(paths):
        if p in anchors:
            continue
        sim = vectors @ (E[i] / max(np.linalg.norm(E[i]), 1e-12))
        near = np.argsort(-sim, kind="stable")[:5]
        weights = np.exp((sim[near] - sim[near[0]]) * 30)
        jitter = np.frombuffer(hashlib.sha256(p.encode()).digest()[:2], dtype=np.uint8) / 255 - .5
        xy[i] = np.clip(np.average(old_xy[near], axis=0, weights=weights) + jitter*.012, lo, hi)
    return xy


def layout_settings():
    return {"model": MODEL_NAME, "sr": SR, "clip_sec": CLIP_SEC,
            "clip_count": CLIP_COUNT, "cache_schema": CACHE_SCHEMA}


def load_layout_anchors(paths, ids, full_rebuild=False):
    """Resolve saved track-ID coordinates to paths; migrate the current HTML once."""
    if full_rebuild:
        return {}
    if LAYOUT_STATE.exists():
        try:
            state = json.loads(LAYOUT_STATE.read_text(encoding="utf-8"))
            if state.get("version") != 1 or state.get("settings") != layout_settings():
                raise ValueError
            saved = state["tracks"]
            anchors = {}
            for path in paths:
                point = saved.get(ids.get(path))
                if (isinstance(point, list) and len(point) == 2
                        and all(isinstance(v, (int, float)) and np.isfinite(v)
                                and 0 <= v <= 1 for v in point)):
                    anchors[path] = point
            return anchors
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            raise ValueError(
                "Saved coordinates are invalid or use different embedding settings. "
                "Choose Rebuild All to recalculate the layout."
            )

    # One-time migration: current map coordinates are the only source of the
    # user's existing layout. Track IDs preserve positions through confirmed moves.
    if not OUT_HTML.exists():
        return {}
    try:
        body = OUT_HTML.read_text(encoding="utf-8").split("const DATA = ", 1)[1]
        previous = json.JSONDecoder().raw_decode(body)[0]
        by_id = {t["trackId"]: [t["x"], t["y"]] for t in previous["tracks"]
                 if t.get("trackId") and all(
                     isinstance(t.get(k), (int, float)) and np.isfinite(t[k])
                     and 0 <= t[k] <= 1 for k in ("x", "y"))}
        by_path = {t["path"]: [t["x"], t["y"]] for t in previous["tracks"]
                   if all(isinstance(t.get(k), (int, float)) and np.isfinite(t[k])
                          and 0 <= t[k] <= 1 for k in ("x", "y"))}
        return {p: by_id.get(ids.get(p), by_path.get(p))
                for p in paths if ids.get(p) in by_id or p in by_path}
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return {}


def layout_state_payload(tracks):
    return {"version": 1, "settings": layout_settings(),
            "tracks": {t["trackId"]: [float(t["x"]), float(t["y"])]
                       for t in tracks}}


def analyze(paths, E, text_emb, essentia, added=None, extra=None, anchors=None):
    names = list(MOODS)
    added = set(added or ())
    nm = len(names)
    base = MUSIC_DIR.rstrip("\\/")
    roots = library_roots(extra)

    # CLAP zero-shot scores are the fallback, and the per-track fallback when a
    # file in the library has no Essentia record.
    if E.size and text_emb is not None:
        S = E @ text_emb.T
        clap_moods = S[:, :nm]
        clap_diff = S[:, nm] - S[:, nm + 1]
    else:
        clap_moods = np.zeros((len(paths), nm))
        clap_diff = np.zeros(len(paths))

    raw = np.zeros((len(paths), nm), dtype=np.float64)
    diff = np.zeros(len(paths), dtype=np.float64)
    extras = []
    missing = 0
    # Evidence is keyed by path relative to MUSIC_DIR, so renaming a folder
    # orphans every record under it. Index the file names once and use a name
    # only when it occurs exactly once: an ambiguous name must stay unmatched
    # rather than borrow another folder's record.
    by_name = {}
    for key in (essentia or {}):
        by_name.setdefault(os.path.basename(key).lower(), []).append(key)
    unique_name = {name: keys[0] for name, keys in by_name.items() if len(keys) == 1}
    from collections import Counter
    counts = Counter(os.path.basename(p).lower() for p in paths)
    matched_by_name = 0
    for i, p in enumerate(paths):
        key = evidence_key(p, base)
        rec = essentia.get(key) if essentia else None
        if rec is None and essentia:
            name_key = unique_name.get(os.path.basename(p).lower())
            if name_key is not None and counts[os.path.basename(p).lower()] == 1:
                rec = essentia[name_key]
                matched_by_name += 1
        if rec is None:
            if essentia:
                missing += 1
            raw[i] = clap_moods[i]
            diff[i] = clap_diff[i]
            extras.append({
                "source": "clap",
                "genre": "", "confidence": None, "voice_prob": None,
                "essentia_mood": "", "essentia_genre": "",
                "essentia_genre_score": "", "essentia_confidence": "",
                "essentia_styles": "", "essentia_instruments": "",
                "genres": [], "styles": [], "instruments": [],
                "christmas_keyword": int(has_christmas_keyword(p)),
            })
            continue

        scores = mood_vector(rec)
        raw[i] = scores
        voice = float(rec.get("voice_score") or 0.0)
        diff[i] = voice - (1.0 - voice)
        top = lambda k, n: [str(x[0]) for x in (rec.get(k) or [])[:n]]
        extras.append({
            "source": "essentia",
            "genre": str(rec.get("genre") or ""),
            "confidence": float(rec.get("mood_score") or 0.0),
            "voice_prob": voice,
            "essentia_mood": str(rec.get("mood") or ""),
            "essentia_genre": str(rec.get("genre") or ""),
            "essentia_genre_score": float(rec.get("genre_score") or 0.0),
            "essentia_confidence": float(rec.get("mood_score") or 0.0),
            "essentia_styles": "; ".join(top("top_styles", 3)),
            "essentia_instruments": "; ".join(top("top_instruments", 3)),
            "genres": top("top_genres", 3),
            "styles": top("top_styles", 3),
            "instruments": top("top_instruments", 3),
            "christmas_keyword": int(has_christmas_keyword(p)),
        })

    if missing:
        print(f"Warning: {missing} track(s) have no Essentia record; CLAP labels used for those.")

    sd = raw.std(0)
    z = (raw - raw.mean(0)) / np.where(sd == 0, 1.0, sd)   # relative to the library
    dsd = diff.std() or 1.0
    vocal_score = (diff - diff.mean()) / dsd

    xy = anchored_layout(paths, E, anchors or {})

    tracks = []
    for i, p in enumerate(paths):
        kw = bool(extras[i]["christmas_keyword"])
        tags = choose_tags(z[i], raw[i], names, kw)
        best_tag = tags[0]
        bj = names.index(best_tag)
        folder = folder_for(p, roots)
        if extras[i]["source"] == "essentia":
            vocals = "vocals" if extras[i]["voice_prob"] >= VOICE_THRESH else "instrumental"
        else:
            vocals = "vocals" if vocal_score[i] >= VOICE_THRESH else "instrumental"
        tracks.append({
            "title": os.path.splitext(os.path.basename(p))[0],
            "folder": folder,
            "path": p,
            "url": Path(p).as_uri(),
            "vocals": vocals,
            "tags": tags,
            "best_tag": best_tag,
            "best_z": round(float(z[i, bj]), 2),
            "best_cos": round(float(raw[i, bj]), 3),
            "z": {names[j]: round(float(z[i, j]), 2) for j in range(nm)},
            "cos": {names[j]: round(float(raw[i, j]), 3) for j in range(nm)},
            **({"presetScores":dict(zip(names,map(float,raw[i])))} if extras[i]["source"]=="clap" else {}),
            "vocal_score": round(float(vocal_score[i]), 2),
            "vocal_cos": round(float(diff[i]), 3),
            "x": round(float(xy[i, 0]), 4),
            "y": round(float(xy[i, 1]), 4),
            "genre": extras[i]["genre"],
            "confidence": extras[i]["confidence"],
            "source": extras[i]["source"],
            "voice_prob": extras[i]["voice_prob"],
            "christmas_keyword": int(has_christmas_keyword(p)),
            **{k: extras[i][k] for k in (
                "essentia_mood", "essentia_genre", "essentia_genre_score",
                "essentia_confidence", "essentia_styles", "essentia_instruments")},
            # Path-only field, so it is filled the same way on both label paths.
            "filename_genre": filename_genre(p),
            # 1 only when this run embedded the track; moved/renamed keep 0.
            "new_since_scan": int(p in added),
        })
    if matched_by_name:
        print(f"Labels: {matched_by_name} track(s) matched by file name (folder changed)")
    return names, tracks


# ----------------------------- ZONES -----------------------------
# Clustering happens on the 2D map, not on the embeddings, so a zone is a blob
# the eye can see and its label sits where the eye expects it. One Ward tree is
# cut twice: sub-zones are therefore always subsets of their zone.
HULL_PAD = 0.022          # normalized units of breathing room around an outline

# Essentia style labels look like "Rock---Pop Rock"; only the child is a name.
# A few MTG instrument labels lose their space ("electricguitar").
PRETTY_TERMS = {
    "acousticguitar": "acoustic guitar",
    "electricguitar": "electric guitar",
    "classicalguitar": "classical guitar",
    "electricpiano": "electric piano",
    "drummachine": "drum machine",
}


def _clean_term(text):
    text = str(text or "").lower().split("---")[-1].strip()
    text = re.sub(r"\s+", " ", text)
    return PRETTY_TERMS.get(text, text)


def _term_sets(track):
    """(genre-ish, instrument-ish) term sets for one track, lowercased."""
    genres = {_clean_term(track.get("essentia_genre"))}
    genres |= {_clean_term(x) for x in (track.get("essentia_styles") or "").split(";")}
    # "Score" alone is too broad for a display label. Keep specific styles,
    # such as "film score", and let zones use a single instrument if needed.
    genres.difference_update(("", "score"))
    instruments = {_clean_term(x) for x in (track.get("essentia_instruments") or "").split(";")}
    instruments.discard("")
    return genres, instruments


def vocal_type(share):
    """instrumental at <=20% vocal tracks, vocals at >=60%, mixed in between."""
    if share <= 0.2:
        return "instrumental"
    if share >= 0.6:
        return "vocals"
    return "mixed vocals"


def dominant_mood(members):
    counts = {}
    for t in members:
        mood = t.get("best_tag") or (t.get("tags") or ["?"])[0]
        counts[mood] = counts.get(mood, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[0][0]


def distinctive_terms(members, library, used=()):
    """Up to two terms: the best genre-ish term, then the best instrument.

    A term's score is its share inside the cluster minus its share in the whole
    library, so a term every track carries ("pop") cannot name anything. Ties
    break alphabetically, which keeps labels repeatable from run to run.
    """
    pools = [_term_sets(t) for t in library]
    mine = [_term_sets(t) for t in members]
    out = []
    for which in (0, 1):
        lib_count, in_count = {}, {}
        for sets in pools:
            for term in sets[which]:
                lib_count[term] = lib_count.get(term, 0) + 1
        for sets in mine:
            for term in sets[which]:
                in_count[term] = in_count.get(term, 0) + 1
        need = max(2, int(round(0.12 * len(members))))   # one fan is not a trend
        best = None
        for term, have in sorted(in_count.items()):
            if have < need or term in used or term in out:
                continue
            score = have / len(members) - lib_count.get(term, 0) / len(library)
            if score <= 0.02:
                continue
            key = (-round(score, 6), term)
            if best is None or key < best[0]:
                best = (key, term)
        if best:
            out.append(best[1])
    return out


def _dedupe(items):
    """Duplicate labels get their dominant mood appended, then a number."""
    seen = {}
    for item in items:
        seen[item["name"]] = seen.get(item["name"], 0) + 1
    used = set()
    for item in items:
        if seen[item["name"]] > 1:
            item["name"] += f" ({item['mood']})"
        base, k = item["name"], 2
        while item["name"].lower() in used:
            item["name"] = f"{base} {k}"
            k += 1
        used.add(item["name"].lower())
    return items


def _hull(points, pad):
    """Convex hull (monotone chain), pushed out so the dots sit inside it."""
    pts = sorted({(float(x), float(y)) for x, y in points})
    cx = sum(p[0] for p in pts) / len(pts)
    cy = sum(p[1] for p in pts) / len(pts)
    hull = []
    if len(pts) >= 3:
        def cross(o, a, b):
            return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])
        lower, upper = [], []
        for p in pts:
            while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
                lower.pop()
            lower.append(p)
        for p in reversed(pts):
            while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
                upper.pop()
            upper.append(p)
        hull = lower[:-1] + upper[:-1]
    if len(hull) < 3:        # one or two tracks, or every point on one line
        r = 0.014
        hull = [(cx - r, cy - r), (cx + r, cy - r), (cx + r, cy + r), (cx - r, cy + r)]
    out = []
    for x, y in hull:
        dx, dy = x - cx, y - cy
        d = (dx * dx + dy * dy) ** 0.5 or 1.0
        out.append([round(x + dx / d * pad, 4), round(y + dy / d * pad, 4)])
    return out


def zones(tracks):
    """Named zone / sub-zone blobs for the map payload ([] when too small)."""
    n = len(tracks)
    if n < 6:
        return []
    try:
        from scipy.cluster.hierarchy import fcluster, linkage
    except Exception as e:
        print("Zones skipped (scipy unavailable):", e)
        return []
    xy = np.array([[float(t.get("x") or 0.0), float(t.get("y") or 0.0)] for t in tracks])
    tree = linkage(xy, method="ward")

    def cut(k, min_size):
        """Lowest cut at or below k that leaves no cluster smaller than min_size."""
        k = max(1, min(int(k), n))
        while k > 1:
            labels = fcluster(tree, k, criterion="maxclust")
            sizes = {}
            for lab in labels:
                sizes[lab] = sizes.get(lab, 0) + 1
            if min(sizes.values()) >= min_size:
                return [int(x) for x in labels]
            k -= 1
        return [1] * n

    # About 250 tracks -> ~7 zones and ~25 sub-zones; never so many that a
    # sub-zone is smaller than 5 tracks (the cut is lowered until it holds).
    kz = max(2, min(14, int(round(n / 35.0)), max(2, n // 5)))
    ks = max(kz, min(40, int(round(n / 10.0)), max(2, n // 5)))
    min_sub = max(1, min(5, n // ks))
    zone_of = cut(kz, 3)
    sub_of = cut(ks, min_sub)

    groups = {}
    for i, z in enumerate(zone_of):
        groups.setdefault(z, []).append(i)

    out = []
    for idx in groups.values():
        members = [tracks[i] for i in idx]
        terms = distinctive_terms(members, tracks)
        share = sum(1 for t in members if t.get("vocals") == "vocals") / len(members)
        out.append({
            "members": idx,
            "terms": terms,
            "mood": dominant_mood(members),
            "name": ", ".join(terms) or dominant_mood(members),
            "n": len(members),
            "v": round(share, 3),
            "vocal": vocal_type(share),
            "x": round(sum(t["x"] for t in members) / len(members), 4),
            "y": round(sum(t["y"] for t in members) / len(members), 4),
            "hull": _hull([(t["x"], t["y"]) for t in members], HULL_PAD),
            "subs": [],
            "_idx": idx,
        })
    # Largest first, so a duplicate name is suffixed on the smaller twin.
    out.sort(key=lambda z: (-z["n"], z["name"]))
    _dedupe(out)

    for zone in out:
        sub_groups = {}
        for i in zone.pop("_idx"):
            sub_groups.setdefault(sub_of[i], []).append(i)
        for sidx in sub_groups.values():
            members = [tracks[i] for i in sidx]
            terms = distinctive_terms(members, tracks, used=set(zone["terms"]))
            share = sum(1 for t in members if t.get("vocals") == "vocals") / len(members)
            zone["subs"].append({
                "members": sidx,
                "terms": terms,
                "mood": dominant_mood(members),
                "name": f"{zone['name']} — {', '.join(terms) or dominant_mood(members)}",
                "n": len(members),
                "v": round(share, 3),
                "vocal": vocal_type(share),
                "x": round(sum(t["x"] for t in members) / len(members), 4),
                "y": round(sum(t["y"] for t in members) / len(members), 4),
                "hull": _hull([(t["x"], t["y"]) for t in members], HULL_PAD * 0.6),
            })
        zone["subs"] = _dedupe(zone["subs"])
        zone["subs"].sort(key=lambda s: (-s["n"], s["name"]))

    out.sort(key=lambda z: (-z["n"], z["name"]))
    return out


def write_csv(names, tracks, *, target=None):
    import csv
    target = OUT_CSV if target is None else Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    # Write beside the target and replace it: a scan can be stopped by the user
    # at any moment, and it must never leave a half-written CSV or map behind.
    tmp = target.with_name(target.name + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        header = ["file", "folder", "vocals", "tags", "best_tag", "best_z", "best_cos"]
        header += [f"z:{n}" for n in names]
        header += [f"cos:{n}" for n in names]
        header += ["vocal_score", "vocal_cos", "path"]
        # Appended Essentia evidence; nothing above this line was renamed.
        header += [
            "essentia_mood", "essentia_genre", "essentia_genre_score",
            "essentia_confidence", "voice_prob", "christmas_keyword",
            "tag_source", "essentia_styles", "essentia_instruments",
            "filename_genre", "new_since_scan",
        ]
        w.writerow(header)
        for t in tracks:
            w.writerow(
                [t["title"], t["folder"], t["vocals"], "; ".join(t["tags"]),
                 t["best_tag"], t["best_z"], t["best_cos"]]
                + [t["z"][n] for n in names]
                + [t["cos"][n] for n in names]
                + [t["vocal_score"], t["vocal_cos"], t["path"]]
                + [t["essentia_mood"], t["essentia_genre"],
                   t["essentia_genre_score"], t["essentia_confidence"],
                   t["voice_prob"], t["christmas_keyword"], t["source"],
                   t["essentia_styles"], t["essentia_instruments"],
                   t["filename_genre"], t["new_since_scan"]]
            )
    os.replace(tmp, target)


# ----------------------------- HTML -----------------------------
def load_template():
    """Read the page shell and resolve local assets for generated file:// maps."""
    try:
        shell = TEMPLATE.read_text(encoding="utf-8").replace(
            "../../templates/icons/", (TEMPLATE.parent / "icons").resolve().as_uri() + "/")
        if "__SUPPORT_PAGE__" in shell:
            support_page = TEMPLATE.with_name("support.html")
            if not support_page.is_file():
                raise FileNotFoundError(support_page)
            shell = shell.replace("__SUPPORT_PAGE__", support_page.resolve().as_uri())
        return shell
    except OSError as e:
        raise SystemExit(f"Missing UI template or support page beside {TEMPLATE} ({e})")


def write_map_shell(target, payload):
    shell = load_template()
    if shell.count("__DATA__") != 1:
        raise ValueError("UI template must contain exactly one __DATA__ placeholder")
    target.parent.mkdir(parents=True, exist_ok=True)
    f = tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                    prefix=".map-shell-", suffix=".tmp", delete=False)
    temp = Path(f.name)
    try:
        with f:
            f.write(shell.replace("__DATA__", payload, 1))
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def refresh_map_shell():
    """Replace a stale or relocated template while preserving its embedded JSON."""
    if OUT_HTML.stat().st_mtime_ns >= TEMPLATE.stat().st_mtime_ns:
        with OUT_HTML.open(encoding="utf-8") as current:
            icon = (TEMPLATE.parent / "icons").resolve().as_uri() + "/Sogravis%20Map.png"
            head = current.read(2048)
            if 'rel="icon"' not in head or f'href="{icon}"' in head:
                return False
    _, marker, body = OUT_HTML.read_text(encoding="utf-8").partition("const DATA = ")
    if not marker:
        raise ValueError("Existing map has no embedded data")
    payload, end = json.JSONDecoder().raw_decode(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("tracks"), list) or not body[end:].lstrip().startswith(";"):
        raise ValueError("Existing map has invalid embedded data")
    write_map_shell(OUT_HTML, body[:end])
    return True


def group_defaults():
    fallback = [{"id": f"preset-{i}", "name": n, "color": PALETTE[i], "labels": dict(MOOD_LABELS[n]),
                 "genres": [], "keywords": list(CHRISTMAS_KEYWORDS) if n == CHRISTMAS_MOOD else []}
                for i, n in enumerate(MOODS)]
    try:
        from app.core.library_groups import validate
        return validate(json.loads((BASE_DIR / "app" / "defaults" / "Default.json").read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, KeyError):
        return fallback


def group_config():
    from app.core import library_groups as groups
    path = MOODS_PATH
    return groups.validate(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else group_defaults()


def assign_groups(defs, tracks, evidence, explain=False, allow_weak=False, music_dir=None):
    from collections import Counter
    from app.core.library_groups import keyword_match, signals
    names = [g["name"] for g in defs]
    by_name = {}
    for key, rec in evidence.items():
        by_name.setdefault(os.path.basename(key).lower(), []).append(rec)
    matrix, hits, reasons = [], [], []
    preset = {g["id"]:g for g in group_defaults()}
    keyword_only = {g["name"] for g in defs if g["id"]=="preset-5" or not (g["genres"] or g["labels"])}
    counts = Counter(os.path.basename(t["path"]).lower() for t in tracks)
    for t in tracks:
        matches = by_name.get(os.path.basename(t["path"]).lower(), [])
        rec = evidence.get(evidence_key(t["path"], music_dir), matches[0] if len(matches) == counts[os.path.basename(t["path"]).lower()] == 1 else {})
        row, why = [], []
        hits.append({g["name"] for g in defs if keyword_match(g,t["path"])})
        for g in defs:
            original = preset.get(g["id"])
            source = t.get("presetScores",t.get("cos",{}))
            if not rec and original and g["labels"]==original["labels"] and not g["genres"]:
                reason, value = "CLAP fallback", source.get(original["name"],0)
            else:
                reason, value = max(signals(g,rec), key=lambda pair:pair[1], default=("No audio evidence",0))
            row.append(value)
            why.append("Filename keyword" if g["name"] in hits[-1] else reason if value else "No matching evidence")
        matrix.append(row)
        reasons.append(why)
    raw = np.asarray(matrix)
    sd = raw.std(0)
    z = (raw - raw.mean(0)) / np.where(sd == 0, 1, sd)
    for i, t in enumerate(tracks):
        cos = dict(zip(names, (round(float(value), 3) for value in raw[i])))
        zs = dict(zip(names, (round(float(value), 2) for value in z[i])))
        tags = select_moods(z[i],raw[i],names,hits[i],keyword_only,allow_weak=allow_weak)
        best = tags[0]
        t.update(tags=tags, best_tag=best, best_z=zs.get(best, 0), best_cos=cos.get(best, 0), cos=cos, z=zs)
        if explain:
            t["reasons"] = dict(zip(names,reasons[i]))
    return names


def preset_rules(defs):
    keys = ("id", "labels", "genres", "keywords")
    def rules(groups):
        return {g["id"]: tuple(g[k] for k in keys) for g in groups}
    return rules(defs) == rules(group_defaults())


def mood_labels(evidence):
    labels = {k for g in group_defaults() for k in g["labels"]}
    labels.update(k for rec in evidence.values() for k in (rec.get("moodtheme") or {}))
    return sorted(labels)


def saved_map():
    return json.JSONDecoder().raw_decode(
        OUT_HTML.read_text(encoding="utf-8").split("const DATA = ",1)[1])[0]


def apply_mood_rules(defs, tracks, evidence, explain=False, *, music_dir=None):
    is_preset = preset_rules(defs)
    rules = sorted(defs,key=lambda g:g["id"]) if is_preset else defs
    assign_groups(rules,tracks,evidence,explain=explain,allow_weak=is_preset,music_dir=music_dir)
    return [g["name"] for g in defs]


def mood_preview(defs, focus):
    payload = saved_map()
    tracks = payload["tracks"]
    before = {t["path"]:t["tags"][0] for t in tracks}
    evidence, _ = load_essentia(quiet=True)
    apply_mood_rules(defs,tracks,evidence or {},explain=True)
    labels = mood_labels(evidence)
    unknown = sorted({k for g in defs for k in g["labels"] if k.lower() not in labels})
    matched = [t for t in tracks if focus in t["tags"]]
    matched.sort(key=lambda t:(t["best_tag"]!=focus,-t["z"][focus],t["title"].casefold()))
    return {"labels":sorted(labels), "unknown":unknown,
            "changed":sum(t["best_tag"]!=before[t["path"]] for t in tracks),
            "primary":sum(t["best_tag"]==focus for t in matched), "matched":len(matched),
            "examples":[{"title":t["title"],"tags":t["tags"],"raw":t["cos"][focus],
                         "z":t["z"][focus],"why":t["reasons"][focus]} for t in matched[:12]]}


def zone_display(items, tracks):
    """Separate evidence terms and mood; mark every duplicate consistently."""
    from collections import Counter
    bases = [" · ".join(z["terms"]) or "Mixed sounds" for z in items]
    repeated = Counter(bases)
    used = set(bases)
    for i,z in enumerate(items):
        if repeated[bases[i]] <= 1 or not z.get("members"):
            continue
        alternative = distinctive_terms([tracks[j] for j in z["members"]],tracks,used=z["terms"])
        if alternative:
            candidate = bases[i]+" · "+alternative[0]
            if candidate not in used:
                used.add(candidate)
                bases[i] = candidate
    counts, ordinal = Counter(bases), Counter()
    for z, base in zip(items,bases):
        ordinal[base] += 1
        j = ordinal[base]-1
        suffix = (" "+(chr(64+j//26) if j>=26 else "")+chr(65+j%26)) if counts[base]>1 else ""
        z["display"] = base + suffix
        if "subs" in z:
            zone_display(z["subs"],tracks)


def write_html(names, tracks, defs=None, evidence=None, *, target=None, api=None):
    target = OUT_HTML if target is None else Path(target)
    colors = {n: PALETTE[i % len(PALETTE)] for i, n in enumerate(names)}
    sources = {t["source"] for t in tracks}
    source = "essentia" if sources == {"essentia"} else (
        "clap" if sources == {"clap"} else "mixed")
    # `fg` is the short payload name for filename_genre; some tracks have none.
    html_tracks = []
    for t in tracks:
        row = dict(t)
        row["fg"] = row.pop("filename_genre", "")
        html_tracks.append(row)
    defs = defs or group_defaults()
    colors.update({g["name"]: g["color"] for g in defs})
    blobs = zones(tracks)
    zone_display(blobs,tracks)
    data = json.dumps({"groups": defs, "preset": group_defaults(), "moods": names, "colors": colors, "source": source,
                       "moodLabels":mood_labels(evidence or {}),
                       "api": os.getenv("EXPLORER_API", "").strip() if api is None else api,
                       # Zones live only here: the CSV contract stays at 33 columns.
                       "zones": blobs,
                       "tracks": html_tracks}, ensure_ascii=False)
    data = data.replace("</", "<\\/")
    write_map_shell(target, data)


def write_build_outputs(names, tracks, defs, evidence):
    """Stage CSV, map and coordinate state; restore the previous set on failure."""
    global OUT_CSV, OUT_HTML
    LAYOUT_STATE.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".map-stage-", dir=LAYOUT_STATE.parent) as stage_name:
        stage = Path(stage_name)
        staged_csv, staged_html = stage / OUT_CSV.name, stage / OUT_HTML.name
        staged_layout = stage / LAYOUT_STATE.name
        final_csv, final_html = OUT_CSV, OUT_HTML
        try:
            OUT_CSV, OUT_HTML = staged_csv, staged_html
            write_csv(names, tracks)
            write_html(names, tracks, defs, evidence)
        finally:
            OUT_CSV, OUT_HTML = final_csv, final_html
        staged_layout.write_text(
            json.dumps(layout_state_payload(tracks), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8")
        targets = [(staged_csv, final_csv), (staged_html, final_html),
                   (staged_layout, LAYOUT_STATE)]
        backups = {}
        for _, target in targets:
            if target.exists():
                backup = stage / (target.name + ".previous")
                shutil.copy2(target, backup)
                backups[target] = backup
        committed = []
        try:
            for staged, target in targets:
                os.replace(staged, target)
                committed.append(target)
        except Exception:
            for target in reversed(committed):
                backup = backups.get(target)
                if backup and backup.exists():
                    os.replace(backup, target)
                else:
                    target.unlink(missing_ok=True)
            raise


# ----------------------------- CHECKS -----------------------------
USAGE = """\
Music Explorer

  python -m app.core.explorer                   build the CSV and HTML in user_data/maps/current/
  python -m app.core.explorer --check           validate artifacts (read-only)
  python -m app.core.explorer --rebuild-layout  recalculate map coordinates and mood assignments
  python -m app.core.explorer --rebuild-all     force CLAP reanalysis and recalculate the layout
  python -m app.core.explorer --help            show this message
"""


def check_artifacts():
    """Validate the artifacts already on disk. Read-only: never embeds or writes."""
    import csv, re

    passed = failed = 0

    def check(name, ok, detail="", warn=False):
        nonlocal passed, failed
        if ok:
            passed += 1
            print(f"PASS  {name}")
        elif warn:
            print(f"WARN  {name} - {detail}")
        else:
            failed += 1
            print(f"FAIL  {name} - {detail}" if detail else f"FAIL  {name}")

    def as_float(text):
        try:
            return float(text)
        except (TypeError, ValueError):
            return None

    def detail_for(bad):
        return ", ".join(str(x) for x in bad[:3]) if bad else "0 data rows"

    def norm_path(text):
        """Compare Windows paths without separator or case noise."""
        return (text or "").replace("\\", "/").strip().lower()

    christmas = CHRISTMAS_MOOD
    base_norm = norm_path(MUSIC_DIR).rstrip("/")
    roots = library_roots()
    root_norms = [(norm_path(folder).rstrip("/"), label) for folder, label in roots]

    # ---- layout: results are disposable, state is not ----
    out_files = sorted(p.name for p in OUT_DIR.iterdir() if p.is_file()) if OUT_DIR.is_dir() else []
    want_files = [OUT_CSV.name, OUT_HTML.name]
    absent = [name for name in want_files if name not in out_files]
    check("output has csv + html", not absent,
          f"missing {absent} - run explorer.py first" if absent else "")
    # The page shell lives in templates/, so the map on disk only carries a
    # template change after a scan. Editing the HTML without rescanning leaves
    # an old map that looks current - warn, because it is silently wrong.
    try:
        map_is_current = OUT_HTML.stat().st_mtime >= TEMPLATE.stat().st_mtime
    except OSError:
        map_is_current = False
    check("map built from the current template", map_is_current,
          "app/frontend/templates/explorer.html is newer than user_data/maps/current/explorer.html - "
          "run explorer.py (or Rescan) to rebuild the map", warn=True)
    # The sort proposal was removed on 2026-11-14. output/ is disposable, so a
    # leftover script from an older run is a FAIL with an actionable message
    # rather than something the tool silently tolerates or deletes.
    stale = [name for name in out_files if name.startswith("move_")]
    check("output has no leftover move files", not stale,
          f"found {stale} - delete them; this tool no longer sorts")
    extra = [name for name in out_files
             if name not in set(want_files) and not name.startswith("move_")
             and not name.endswith(".tmp")]
    check("output has no unexpected files", not extra, f"found {extra}")
    # Writes are temp+replace, so a scan stopped mid-write leaves a `.tmp` and
    # keeps the previous csv/html intact. That is not corruption: warn only.
    leftovers = [name for name in out_files if name.endswith(".tmp")]
    check("output has no interrupted writes", not leftovers,
          f"found {leftovers} - a scan was stopped while writing; the next scan replaces it",
          warn=True)
    out_dirs = sorted(p.name for p in OUT_DIR.iterdir() if p.is_dir()) if OUT_DIR.is_dir() else []
    check("output has no subdirectories", not out_dirs, f"found {out_dirs}")
    check("cache file present", CACHE.exists(),
          f"{CACHE} missing - run explorer.py first")
    check("tag evidence present", TAGS_JSON.exists(),
          f"{TAGS_JSON} missing - CLAP fallback is legal", warn=True)
    generated = [name for name in ("clap_ranked.csv", "explorer.html", "embeddings.npz",
                                   "essentia_tags.json") if (BASE_DIR / name).exists()]
    check("repo root has no generated artifacts", not generated, f"found {generated}")

    # ---- CSV: header, vocabulary, tag rules, evidence ----
    defs = group_config()
    configured = [g["name"] for g in defs]
    custom = not preset_rules(defs)
    want_header = (["file", "folder", "vocals", "tags", "best_tag", "best_z", "best_cos"]
                   + [f"z:{m}" for m in configured] + [f"cos:{m}" for m in configured]
                   + ["vocal_score", "vocal_cos", "path"]
                   + ["essentia_mood", "essentia_genre", "essentia_genre_score",
                      "essentia_confidence", "voice_prob", "christmas_keyword",
                      "tag_source", "essentia_styles", "essentia_instruments",
                      "filename_genre", "new_since_scan"])

    header, rows, csv_err = [], [], ""
    if OUT_CSV.exists():
        try:
            with open(OUT_CSV, newline="", encoding="utf-8-sig") as f:
                reader = csv.DictReader(f)
                header = list(reader.fieldnames or [])
                # Normalise short rows so a malformed file FAILs instead of raising.
                rows = [{k: (v if v is not None else "") for k, v in r.items()} for r in reader]
        except Exception as e:
            csv_err = f"clap_ranked.csv unreadable: {e}"
    else:
        csv_err = "clap_ranked.csv missing - run explorer.py first"

    missing_cols = [c for c in want_header if c not in header]
    if rows and missing_cols:
        csv_err = f"header missing columns: {missing_cols[:3]}"
        rows = []

    check("csv parses", not csv_err and bool(header), csv_err or "no header row")
    check("csv has rows", bool(rows), csv_err or "0 data rows")
    check("header exactly as specified", header == want_header,
          "" if header == want_header else (csv_err or f"got {len(header)} columns: {header}"))

    # Apply the original six-rule checks to their stable preset identities.
    if not custom and defs != group_defaults():
        original = {g["id"]:g["name"] for g in group_defaults()}
        aliases = {g["name"]:original[g["id"]] for g in defs}
        for row in rows:
            cols = {prefix + aliases[n]: row[prefix + n] for n in configured for prefix in ("z:", "cos:")}
            row.update(cols)
            row["tags"] = "; ".join(aliases.get(n, n) for n in row["tags"].split("; "))
            row["best_tag"] = aliases.get(row["best_tag"], row["best_tag"])

    tags = [[t for t in (r.get("tags") or "").split("; ") if t] for r in rows]

    bad = [r["file"] for r, ts in zip(rows, tags) if not ts]
    check("tags non-empty", bool(rows) and not bad, csv_err or detail_for(bad))

    vocabulary = configured + ["Ungrouped"] if custom else MOODS
    bad = [f"{r['file']}: {t}" for r, ts in zip(rows, tags) for t in ts if t not in vocabulary]
    check("tags in MOODS vocabulary", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = [r["file"] for r, ts in zip(rows, tags) if len(ts) > (len(configured) if custom else MAX_TAGS)]
    check("group tag count" if custom else "at most 3 tags", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = [r["file"] for r, ts in zip(rows, tags) if ts and r["best_tag"] != ts[0]]
    check("best_tag is tags[0]", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = []
    for r, ts in zip(rows, tags):
        value = 0 if custom and ts == ["Ungrouped"] else as_float(r.get(f"z:{r['best_tag']}", ""))
        best = as_float(r["best_z"])
        if value is None or best is None or abs(value - best) > 1e-6:
            bad.append(r["file"])
    check("best_z equals z:<best_tag>", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = []
    for r, ts in zip(rows, tags):
        value = 0 if custom and ts == ["Ungrouped"] else as_float(r.get(f"cos:{r['best_tag']}", ""))
        best = as_float(r["best_cos"])
        if value is None or best is None or abs(value - best) > 1e-6:
            bad.append(r["file"])
    check("best_cos equals cos:<best_tag>", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = [f"{r['file']}: {r['christmas_keyword']!r}" for r in rows
           if r["christmas_keyword"] not in ("0", "1")]
    check("christmas_keyword is 0 or 1", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = [f"{r['file']}: {r.get('new_since_scan')!r}" for r in rows
           if r.get("new_since_scan") not in ("0", "1")]
    check("new_since_scan is 0 or 1", bool(rows) and not bad, csv_err or detail_for(bad))

    # First tag = the highest-z mood that clears both bars; when nothing
    # clears them, the highest-z mood overall (a track is always placed).
    # Expressed as the equivalent negative test so 2-3 decimal CSV rounding
    # cannot produce a false failure: no OTHER mood may have a higher z while
    # also clearing both bars, and a first tag below THRESH must be the global
    # maximum. Ties are legal. Only a confirmed keyword ("1") is exempt.
    if custom:
        bad = []
        for row, actual in zip(rows, tags):
            values = {n: as_float(row.get("cos:" + n)) for n in configured}
            zs = {n:as_float(row.get("z:"+n)) for n in configured}
            from app.core.library_groups import keyword_match
            pinned = [g["name"] for g in defs if keyword_match(g,row["path"])][:MAX_TAGS]
            only = {g["name"] for g in defs if g["id"]=="preset-5" or not (g["genres"] or g["labels"])}
            if any(v is None or not -1 <= v <= 1 for v in values.values()) or any(v is None for v in zs.values()):
                bad.append(row["file"])
                continue
            audio = actual[len(pinned):]
            valid = [n for n in audio if n in values and n not in only and n not in pinned]
            if (actual[:len(pinned)] != pinned or len(actual)>MAX_TAGS or len(set(actual))!=len(actual)
                or (actual==["Ungrouped"] and (pinned or any(values[n]>.001 for n in configured if n not in only)))
                or (actual!=["Ungrouped"] and (valid!=audio
                    or any(zs[a]+.011<zs[b] for a,b in zip(valid,valid[1:]))
                    or any(zs[n]<THRESH-.006 or values[n]<MIN_RAW-.001 for n in valid if pinned or len(valid)>1)))):
                bad.append(row["file"])
        check("configured groups match score columns", bool(rows) and not bad, csv_err or detail_for(bad))
    else:
        Z_TOL, RAW_TOL = 0.006, 0.001
        bad = []
        for r, ts in zip(rows, tags):
            if r["christmas_keyword"] == "1":
                continue
            zs = {m: as_float(r.get(f"z:{m}", "")) for m in MOODS if m != christmas}
            rs = {m: as_float(r.get(f"cos:{m}", "")) for m in MOODS if m != christmas}
            if not ts or any(v is None for v in zs.values()) or any(v is None for v in rs.values()):
                bad.append(r["file"])
                continue
            first = zs.get(ts[0])
            if first is None:
                bad.append(f"{r['file']}: first tag {ts[0]!r} is not a mood")
                continue
            skipped = [m for m in zs
                       if m not in ts and zs[m] > first + Z_TOL
                       and zs[m] >= THRESH and rs[m] >= MIN_RAW - RAW_TOL]
            if skipped:
                bad.append(f"{r['file']}: {ts[0]} z={first} but {skipped[0]} "
                           f"z={zs[skipped[0]]} also qualifies")
            elif first < THRESH - Z_TOL:
                top = max(zs.values())
                if abs(first - top) > Z_TOL:
                    bad.append(f"{r['file']}: weak {ts[0]} z={first} is not the max {top}")
        check("non-keyword first tag is the best qualifying mood", bool(rows) and not bad,
              csv_err or detail_for(bad))

        # Additional tags must clear both the library-relative z and the absolute
        # raw floor. Christmas is keyword-gated instead and exempt from both.
        bad = []
        for r, ts in zip(rows, tags):
            for t in ts[1:]:
                if t == christmas:
                    continue
                value = as_float(r.get(f"z:{t}", ""))
                raw = as_float(r.get(f"cos:{t}", ""))
                if value is None or raw is None or value < THRESH or raw < MIN_RAW:
                    bad.append(f"{r['file']}: {t}")
                    break
        check("extra tags clear z and raw floors", bool(rows) and not bad, csv_err or detail_for(bad))

        bad = [r["file"] for r, ts in zip(rows, tags)
               if christmas in ts and r["christmas_keyword"] != "1"]
        check("Christmas tag requires keyword", bool(rows) and not bad, csv_err or detail_for(bad))

        bad = [r["file"] for r, ts in zip(rows, tags)
               if r["christmas_keyword"] == "1" and (not ts or ts[0] != christmas or christmas not in ts)]
        check("keyword row leads with Christmas", bool(rows) and not bad, csv_err or detail_for(bad))

    # Tagger evidence vs CSV. JSON keys are relative to MUSIC_DIR; CSV paths
    # are absolute, so compare normalised suffixes.
    essentia, _ = load_essentia(quiet=True)
    evidence = {norm_path(k): rec for k, rec in essentia.items()}
    evidence_present = TAGS_JSON.exists() and bool(evidence)

    # Unique file names, mirroring analyze(): a renamed folder orphans the
    # relative key, and a basename that occurs exactly once is unambiguous.
    by_name = {}
    for key in evidence:
        by_name.setdefault(key.rsplit("/", 1)[-1], []).append(key)
    unique_name = {name: keys[0] for name, keys in by_name.items() if len(keys) == 1}

    from collections import Counter
    file_counts = Counter(os.path.basename(r["path"]).lower() for r in rows)
    def record_key(path):
        p = norm_path(path)
        if p in evidence:
            return p
        if base_norm and p.startswith(base_norm + "/"):
            rel = p[len(base_norm) + 1:]
            if rel in evidence:
                return rel
        for key in evidence:
            # A bare basename can sit at MUSIC_DIR's root and is matched by the
            # prefix branch above; suffix-matching it here would let any file
            # with the same name count as covered.
            if "/" in key and p.endswith("/" + key):
                return key
        name = p.rsplit("/", 1)[-1]
        return unique_name.get(name) if file_counts[name] == 1 else None

    covered = [r for r in rows if record_key(r["path"]) is not None]

    # Malformed records must produce a FAIL line, not a traceback: SPEC says
    # every failure path prints one actionable sentence. mood_vector() raises
    # on a non-dict record or a non-dict moodtheme, so probe it per row.
    bad = []
    for r in covered:
        try:
            vec = mood_vector(evidence[record_key(r["path"])])
            ok = (len(vec) == len(MOODS)
                  and all(isinstance(v, (int, float)) and float(v) == float(v) for v in vec))
        except Exception as e:
            bad.append(f"{r['file']}: {type(e).__name__}")
            continue
        if not ok:
            bad.append(f"{r['file']}: bad mood scores")
    check("evidence records are usable", bool(rows) and not bad, csv_err or detail_for(bad))

    # Recompute cos:Christmas from the evidence when available. With no
    # evidence, only an identical constant on every keyword row is fabricated.
    ch_idx = MOODS.index(christmas)
    keyword_rows = [r for r in rows if r["christmas_keyword"] == "1"]
    bad = []
    if custom:
        try:
            fallback = {t["path"]:t.get("presetScores",{}) for t in saved_map()["tracks"]}
            expected = [{"path":r["path"],"presetScores":fallback.get(r["path"],{})} for r in rows]
            apply_mood_rules(defs,expected,essentia)
            for r,t,actual in zip(rows,expected,tags):
                if actual!=t["tags"] or any(
                    abs(float(r["cos:"+n])-t["cos"][n])>.001 or abs(float(r["z:"+n])-t["z"][n])>.001
                    for n in configured):
                    bad.append(r["file"])
        except (ValueError, TypeError, AttributeError, OSError, IndexError, KeyError) as e:
            bad.append(str(e))
    elif evidence_present:
        for r in keyword_rows:
            if r["tag_source"] != "essentia":
                continue
            key = record_key(r["path"])
            if key is None:
                continue
            try:
                expected = mood_vector(evidence[key])[ch_idx]
            except Exception as e:
                bad.append(f"{r['file']} (unusable evidence: {type(e).__name__})")
                continue
            raw = as_float(r.get(f"cos:{christmas}", ""))
            if raw is None or abs(raw - expected) > 1e-3:
                bad.append(f"{r['file']} ({raw} vs {expected:.3f})")
    elif len(keyword_rows) >= 2:
        # One keyword track can never prove a fabricated constant, so only a
        # repeated value across two or more rows is evidence of a floor.
        values = [as_float(r.get(f"cos:{christmas}", "")) for r in keyword_rows]
        if any(v is None for v in values) or len(set(values)) == 1:
            bad = [r["file"] for r in keyword_rows]
    check("group scores match evidence" if custom else "cos:Christmas matches evidence", bool(rows) and not bad, csv_err or detail_for(bad))

    sources = {r["tag_source"] for r in rows}
    if not rows:
        check("tag_source matches evidence", False, csv_err or "0 data rows")
    elif not evidence_present:
        bad = [r["file"] for r in rows if r["tag_source"] != "clap"]
        check("tag_source matches evidence", not bad,
              f"tag evidence missing but CSV says essentia: {len(bad)} row(s), e.g. {bad[:3]}")
    elif len(covered) == len(rows):
        bad = [r["file"] for r in rows if r["tag_source"] != "essentia"]
        check("tag_source matches evidence", not bad,
              f"evidence covers every row but CSV says clap: {len(bad)} row(s), e.g. {bad[:3]}")
    elif not covered:
        bad = [r["file"] for r in rows if r["tag_source"] != "clap"]
        check("tag_source matches evidence", not bad,
              f"evidence has no matching paths but CSV says essentia: {len(bad)} row(s), e.g. {bad[:3]}")
    else:
        check("tag_source matches evidence", True)

    if not rows:
        check("single tag_source across rows", False, csv_err or "0 data rows")
    elif len(sources) > 1:
        counts = ", ".join(f"{s}={sum(r['tag_source'] == s for r in rows)}" for s in sorted(sources))
        check("single tag_source across rows", False, f"mixed label state: {counts}", warn=True)
    elif evidence_present and len(covered) < len(rows):
        check("single tag_source across rows", False,
              f"mixed label state: evidence covers {len(covered)}/{len(rows)} rows", warn=True)
    else:
        check("single tag_source across rows", True)

    bad = []
    for r in rows:
        if r["tag_source"] != "essentia":
            continue
        value = as_float(r["voice_prob"])
        if value is None or not 0.0 <= value <= 1.0:
            bad.append(r["file"])
    check("voice_prob numeric in [0,1]", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = []
    for r in rows:
        value = as_float(r["voice_prob"])
        if r["tag_source"] != "essentia" or value is None:
            continue
        want = "vocals" if value >= VOICE_THRESH else "instrumental"
        if r["vocals"] != want:
            bad.append(r["file"])
    check("vocals agrees with voice_prob", bool(rows) and not bad, csv_err or detail_for(bad))

    bad = []
    for r in rows:
        if r["tag_source"] != "essentia":
            continue
        for col in ("essentia_genre_score", "essentia_confidence"):
            value = as_float(r[col])
            if value is None or not 0.0 <= value <= 1.0:
                bad.append(f"{r['file']}: {col}")
    check("essentia scores in [0,1]", bool(rows) and not bad, csv_err or detail_for(bad))

    if not os.path.isdir(MUSIC_DIR):
        check("csv paths exist", False, "paths unreachable - check MUSIC_DIR")
    else:
        missing = [r["file"] for r in rows if not os.path.exists(r["path"])]
        check("csv paths exist", bool(rows) and not missing,
              csv_err or (f"{len(missing)} missing, e.g. {missing[:3]}" if missing else "0 data rows"))

    paths = [r["path"] for r in rows]
    seen, dupes = set(), []
    for p in paths:
        if p in seen and p not in dupes:
            dupes.append(p)
        seen.add(p)
    check("no duplicate paths", bool(rows) and not dupes, csv_err or detail_for(dupes))

    bad = [r["file"] for r in rows
           if os.path.splitext(os.path.basename(r["path"]))[0] != r["file"]]
    check("file matches path basename", bool(rows) and not bad, csv_err or detail_for(bad))

    # filename_genre is derived from the track NAME alone, so it can be
    # recomputed exactly. A value that is neither empty nor a canonical label
    # is a mismatch too - the same single check covers both.
    known_genres = set(FILENAME_GENRES.values())
    bad = []
    for r in rows:
        got = r["filename_genre"]
        want = filename_genre(r["path"])
        if got and got not in known_genres:
            bad.append(f"{r['file']}: not a known genre ({got!r})")
        elif got != want:
            bad.append(f"{r['file']}: {got!r} != {want!r}")
    check("filename_genre matches file name", bool(rows) and not bad,
          csv_err or detail_for(bad))

    bad = []
    for r in rows:
        p = norm_path(r["path"])
        if not any(p.startswith(root + "/") for root, _ in root_norms):
            bad.append(r["file"])
    check("path under a library root", bool(rows) and not bad, csv_err or detail_for(bad))

    # analyze() uses the FIRST folder segment under the owning root (a nested
    # album folder does not change `folder`), so match that contract.
    bad = []
    for r in rows:
        want = folder_for(r["path"], roots)
        if r["folder"] != want:
            bad.append(f"{r['file']}: {r['folder']} != {want}")
    check("folder matches path", bool(rows) and not bad, csv_err or detail_for(bad))

    # Extra folders live in `.env` beside MUSIC_DIR; optional, but every entry
    # must be an existing absolute directory outside MUSIC_DIR.
    bad = []
    raw = read_env_value(EXTRA_KEY)
    for item in parse_extra_dirs(raw or ""):
        if not os.path.isabs(item):
            bad.append(f"not absolute: {item}")
        elif not os.path.isdir(item):
            bad.append(f"missing: {item}")
        elif inside(item, MUSIC_DIR):
            bad.append(f"inside MUSIC_DIR: {item}")
    check("extra folders in .env are valid", not bad, detail_for(bad))

    # ---- HTML: the map must show exactly what the CSV says ----
    html_text, html_err = None, ""
    if OUT_HTML.exists():
        try:
            html_text = OUT_HTML.read_text(encoding="utf-8")
        except Exception as e:
            html_err = f"explorer.html unreadable: {e}"
    else:
        html_err = "explorer.html missing - run explorer.py first"

    check("html readable", html_text is not None, html_err)
    check("no __DATA__ placeholder", html_text is not None and "__DATA__" not in html_text,
          html_err or "found __DATA__ in explorer.html")

    html_data, html_data_err = None, html_err or "const DATA payload not found"
    if html_text is not None:
        match = re.search(r"const DATA = (\{.*?\});\s*const T", html_text, re.S)
        if match:
            try:
                parsed = json.loads(match.group(1))
                if isinstance(parsed, dict):
                    html_data = parsed
                    html_data_err = ""
                else:
                    html_data_err = "const DATA is not a JSON object"
            except Exception as e:
                html_data_err = f"const DATA is not valid JSON: {e}"
    check("html payload parses", html_data is not None, html_data_err)

    if not LAYOUT_STATE.exists():
        check("saved coordinate state compatible", True, "will migrate from the current map")
    else:
        try:
            layout = json.loads(LAYOUT_STATE.read_text(encoding="utf-8"))
            layout_tracks = layout.get("tracks", {})
            map_tracks = html_data.get("tracks", []) if html_data else []
            map_ids = {t.get("trackId") for t in map_tracks}
            coords_ok = (layout.get("version") == 1
                         and layout.get("settings") == layout_settings()
                         and isinstance(layout_tracks, dict)
                         and map_ids == set(layout_tracks)
                         and all(isinstance(point, list) and len(point) == 2
                                 and all(isinstance(v, (int, float)) and np.isfinite(v)
                                         and 0 <= v <= 1 for v in point)
                                 for point in layout_tracks.values()))
            check("saved coordinate state compatible", coords_ok,
                  "settings, track IDs or coordinates do not match the map")
        except (OSError, ValueError, AttributeError, TypeError):
            check("saved coordinate state compatible", False, "could not read layout.json")

    if html_data is None:
        check("html track count == csv rows", False, html_data_err)
    elif not rows:
        check("html track count == csv rows", False, csv_err or "0 data rows")
    else:
        html_tracks = html_data.get("tracks")
        n_html = len(html_tracks) if isinstance(html_tracks, list) else 0
        check("html track count == csv rows", n_html == len(rows), f"{n_html} vs {len(rows)}")

    if html_data is None:
        check("every csv row in html", False, html_data_err)
    elif not rows:
        check("every csv row in html", False, csv_err or "0 data rows")
    else:
        html_tracks = html_data.get("tracks")
        have = {(t.get("title"), t.get("folder"))
                for t in (html_tracks if isinstance(html_tracks, list) else [])
                if isinstance(t, dict)}
        missing = [(r["file"], r["folder"]) for r in rows if (r["file"], r["folder"]) not in have]
        check("every csv row in html", not missing, detail_for(missing))

    if html_data is None:
        check("html moods == MOODS", False, html_data_err)
    else:
        moods = html_data.get("moods")
        ok = isinstance(moods, list) and moods == configured and "Uncertain" not in moods
        check("html moods == MOODS", ok, f"got {moods}")

    # ---- zones: every track placed, sub-zones nested, no label collisions ----
    zone_data = html_data.get("zones") if isinstance(html_data, dict) else None
    n_payload = len(html_data.get("tracks") or []) if isinstance(html_data, dict) else 0
    problems, covered = [], 0
    if html_data is not None:
        if not isinstance(zone_data, list):
            problems.append("zones is not a list")
            zone_data = []
        elif n_payload >= 6 and not zone_data:
            problems.append("no zones in the payload")
        znames = [z.get("name") for z in zone_data if isinstance(z, dict)]
        if len(set(znames)) != len(znames):
            problems.append("duplicate zone names")
        for z in zone_data:
            subs = z.get("subs") or []
            if sum(int(s.get("n") or 0) for s in subs) != int(z.get("n") or 0):
                problems.append(f"{z.get('name')}: sub-zone counts do not add up")
            if len(z.get("hull") or []) < 3:
                problems.append(f"{z.get('name')}: outline needs 3+ points")
            covered += int(z.get("n") or 0)
        if zone_data and covered != n_payload:
            problems.append(f"zones cover {covered} of {n_payload} tracks")
    check("html zones nest and cover every track",
          html_data is not None and not problems, html_data_err or detail_for(problems))
    tiny = [
        f"{s.get('name')} ({s.get('n')})"
        for z in (zone_data if isinstance(zone_data, list) else [])
        for s in (z.get("subs") or [])
        if int(s.get("n") or 0) < 5 and n_payload >= 25]
    check("every sub-zone has at least 5 tracks", not tiny, detail_for(tiny), warn=True)

    # ---- cache: metadata must match the active config ----
    E, cache_meta, cache_paths, cache_sizes, cache_err = None, {}, [], None, ""
    if CACHE.exists():
        try:
            with np.load(CACHE, allow_pickle=False) as d:
                E = np.array(d["embs"], dtype=np.float64)
                meta_keys = ("model", "sr", "clip_sec", "clip_count", "schema")
                cache_meta = {k: d[k].item() for k in meta_keys if k in d.files}
                cache_paths = [str(p) for p in d["paths"]]
                cache_sizes = np.array(d["sizes"], dtype=np.int64) if "sizes" in d.files else None
        except Exception as e:
            E, cache_meta, cache_paths, cache_sizes = None, {}, [], None
            cache_err = f"cache unreadable: {e}"
    else:
        cache_err = f"{CACHE} missing - run explorer.py first"
    check("cache loads (allow_pickle=False)", E is not None, cache_err)

    if E is None:
        check("cache metadata matches config", False, cache_err)
    else:
        expected = {"model": MODEL_NAME, "sr": SR, "clip_sec": CLIP_SEC,
                    "clip_count": CLIP_COUNT, "schema": CACHE_SCHEMA}
        bad = [f"{k}={cache_meta.get(k)!r} != {v!r}" for k, v in expected.items()
               if cache_meta.get(k) != v]
        check("cache metadata matches config", not bad, ", ".join(bad))

    # The cache records the size it embedded, so a file edited in place (same
    # path, new content) cannot be silently reused.
    if E is None or cache_sizes is None:
        check("cache sizes match files", False,
              cache_err or "cache has no sizes - re-run explorer.py")
    else:
        bad = [p for p, s in zip(cache_paths, cache_sizes)
               if inspect(p)[0] != int(s)]
        check("cache sizes match files", len(cache_sizes) == len(cache_paths) and not bad,
              f"{len(bad)} track(s) changed since the cache was written")

    if E is None:
        check("cache rows == csv rows", False, cache_err)
    elif not rows:
        check("cache rows == csv rows", False, csv_err or "0 data rows")
    else:
        check("cache rows == csv rows", len(E) == len(rows), f"{len(E)} vs {len(rows)}")

    if E is None:
        check("cache paths match csv paths", False, cache_err)
    elif not rows:
        check("cache paths match csv paths", False, csv_err or "0 data rows")
    else:
        want = {norm_path(r["path"]) for r in rows}
        got = {norm_path(p) for p in cache_paths}
        missing, extra = sorted(want - got), sorted(got - want)
        detail = (f"{len(missing)} csv path(s) not in cache, "
                  f"{len(extra)} cache path(s) not in csv")
        if missing or extra:
            detail += f"; e.g. {missing[:2] or extra[:2]}"
        check("cache paths match csv paths", want == got, detail)

    if E is None:
        check("embeddings finite", False, cache_err)
    elif E.ndim != 2 or len(E) == 0:
        check("embeddings finite", False, f"bad shape {getattr(E, 'shape', None)}")
    else:
        ok = bool(np.isfinite(E).all()) and bool((np.linalg.norm(E, axis=1) > 0).all())
        check("embeddings finite", ok, "" if ok else "non-finite values or zero-norm rows")

    if E is None:
        check("embeddings not degenerate", False, cache_err)
    elif E.ndim != 2 or len(E) < 2:
        check("embeddings not degenerate", False, "need at least 2 embeddings to compare")
    else:
        norm = np.linalg.norm(E, axis=1, keepdims=True)
        En = E / np.where(norm == 0, 1.0, norm)
        sims = (En @ En.T)[np.triu_indices(len(En), 1)]
        mean = float(sims.mean()) if sims.size else float("nan")
        check("embeddings not degenerate", np.isfinite(mean) and mean < 0.95,
              f"mean pairwise cosine={mean:.3f}")

    # ---- repo hygiene: no absolute library path in tracked source ----
    # Built from parts so the scan cannot match its own pattern text. The
    # lookbehind keeps URL schemes from looking like drive paths.
    drive = re.compile("(?<![A-Za-z])[A-Za-z]:" + r"[\\/]")
    unc = re.compile(r"\\\\" + "[A-Za-z0-9._-]+" + r"\\" + "[A-Za-z0-9._$-]+")

    scanned = ["app/core/explorer.py"]
    scanned += sorted(f"app/analysis/tagger/{p.name}" for p in (BASE_DIR / "app" / "analysis" / "tagger").glob("*.py"))
    for extra in ("app/analysis/tagger/setup_wsl.sh", "opencode.json"):
        if (BASE_DIR / extra).is_file():
            scanned.append(extra)

    for name in scanned:
        try:
            text = (BASE_DIR / name).read_text(encoding="utf-8")
        except Exception as e:
            check(f"no absolute library path in {name}", False, f"unreadable: {e}")
            continue
        hits = [f"{name}:{i}" for i, line in enumerate(text.splitlines(), 1)
                if drive.search(line) or unc.search(line)]
        check(f"no absolute library path in {name}", not hits, f"found {', '.join(hits[:3])}")

    try:
        source = (BASE_DIR / "app" / "core" / "explorer.py").read_text(encoding="utf-8")
    except Exception:
        source = ""
    check("MUSIC_DIR comes from env", 'os.getenv("MUSIC_DIR"' in source,
          "explorer.py does not read MUSIC_DIR via os.getenv")

    print(f"\n{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


def scan_sources(extra=None, roots=None):
    """Every audio file under MUSIC_DIR plus every registered extra folder."""
    files, seen = [], set()
    for root, _label in (roots if roots is not None else library_roots(extra)):
        for path in scan_library(root):
            key = os.path.normcase(os.path.abspath(path))
            if key not in seen:
                seen.add(key)
                files.append(path)
    return files


def map_matches_library(roots):
    """True only when the published map and embeddings already cover this library."""
    try:
        if not OUT_CSV.is_file() or not OUT_HTML.is_file():
            return False
        mapped = set()
        with open(OUT_CSV, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                path = row.get("path")
                if not path:
                    return False
                mapped.add(os.path.normcase(os.path.abspath(path)))

        current = {}
        for path in scan_sources(roots=roots):
            size, mtime_ns = inspect(path)
            if size is None:
                return False
            current[os.path.normcase(os.path.abspath(path))] = (mtime_ns, size)
        if len(current) < 2 or mapped != set(current):
            return False

        cache = load_cache()
        cached = {
            os.path.normcase(os.path.abspath(path)): entry[:2]
            for path, entry in cache.items()
        }
        # Library Scan is about audio files, not template or label edits.
        # Update Map and Rebuild All use the explicit build path.
        return cached == current
    except (OSError, ValueError, KeyError, TypeError):
        return False


# ----------------------------- MAIN -----------------------------
def main(full_rebuild=False, *, force_analysis=False):
    require_music_dir()
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    extra = load_extra_sources()
    files = scan_sources(extra)
    print(f"Found {len(files)} tracks")
    if extra:
        print(f"Extra folders: {len(extra)} (outside MUSIC_DIR)")
    if len(files) < 2:
        print("Need at least 2 tracks - check MUSIC_DIR in .env.")
        raise SystemExit(1)

    # Self-heal paths before anything is scored: a track dragged into another
    # folder, or renamed in place, keeps its embedding. Ambiguous matches are
    # never guessed; those tracks are embedded again as new.
    current = []
    for path in files:
        size, mtime_ns = inspect(path)
        if size is not None:
            current.append((path, size, mtime_ns))
    cache, stats, relocations = reconcile(load_cache(), current)
    changes = [f"{stats['moved']} moved (cache reused)"] if stats["moved"] else []
    changes += [f"{stats['renamed']} renamed"] if stats["renamed"] else []
    changes += [f"{stats['new']} new"] if stats["new"] else []
    changes += [f"{stats['removed']} removed"] if stats["removed"] else []
    print("Library: " + (", ".join(changes) if changes else f"unchanged ({len(files)} tracks)"))
    if relocations:
        moved_records = rekey_evidence(relocations)
        if moved_records:
            print(f"Evidence: {moved_records} record(s) rekeyed in {TAGS_JSON.name}")

    strict_essentia = essentia_required()
    essentia, meta = load_essentia(quiet=strict_essentia)
    if strict_essentia:
        require_essentia_evidence(files, essentia, meta)
    if essentia:
        print(f"Essentia labels: {len(essentia)} tracks from {TAGS_JSON.name}")
        if meta.get("partial"):
            print("Warning: the Essentia file is partial - run the tagger again.")
    else:
        print(f"No {TAGS_JSON} - falling back to CLAP zero-shot labels.")

    prompts = [MOOD_PROMPTS[m] for m in MOODS] + [VOCAL_PROMPT, INSTR_PROMPT]
    print("MAP_PROGRESS 1/4 Checking embeddings", flush=True)
    paths, E, text_emb, added = (embed_all(files, prompts, cache, force_analysis=True)
                                if force_analysis else embed_all(files, prompts, cache))
    if len(paths) < 2:
        print(f"ERROR: Need at least 2 usable tracks (found {len(paths)}). "
              "Check the library folder and that the files are valid audio.", flush=True)
        raise SystemExit(1)

    from app.core import library_groups as groups
    history_path = DATA_DIR / "additions.json"
    previous = json.loads(history_path.read_text(encoding="utf-8")) if history_path.exists() else None
    history = groups.batches(previous, paths, relocations)
    history["ids"] = groups.track_ids((previous or {}).get("ids", {}), paths, relocations)
    try:
        anchors = load_layout_anchors(paths, history["ids"], full_rebuild)
    except ValueError as e:
        raise SystemExit(str(e))
    if full_rebuild:
        print("Full rebuild: recalculating all map coordinates and mood assignments.")
    print("MAP_PROGRESS 2/4 Placing tracks", flush=True)
    names, tracks = analyze(paths, E, text_emb, essentia, added, extra, anchors)
    if strict_essentia and any(t.get("source") != "essentia" for t in tracks):
        raise SystemExit(ESSENTIA_SETUP_ERROR)
    defs = group_config()
    if not MOODS_PATH.exists():
        groups.store(MOODS_PATH, defs)
    names = apply_mood_rules(defs,tracks,essentia or {})
    override_path = DATA_DIR / "track-overrides.json"
    overrides = json.loads(override_path.read_text(encoding="utf-8")) if override_path.exists() else {}
    for t in tracks:
        t["trackId"] = history["ids"][t["path"]]
        t["override"] = overrides.get(t["trackId"], {})
        batch = history["paths"][t["path"]]
        t["addition_age"] = history["sequence"] - batch + 1 if batch else 0
    print("MAP_PROGRESS 3/4 Writing map", flush=True)
    write_build_outputs(names, tracks, defs, essentia)
    groups.store(history_path, history)
    vocal_n = sum(t["vocals"] == "vocals" for t in tracks)
    weak = sum(t["best_z"] < THRESH for t in tracks)
    print(f"Vocals: {vocal_n}/{len(tracks)} | weak mood calls (z<{THRESH}): {weak} | "
          f"Labels: {tracks[0]['source'] if len({t['source'] for t in tracks}) == 1 else 'mixed'}")
    print(f"\nDone. Open {OUT_HTML} in Chrome or Edge.  Table: {OUT_CSV}")


if __name__ == "__main__":
    args = sys.argv[1:]
    if args in ([], ["--rebuild-layout"], ["--rebuild-all"]):
        prepare_user_data(BASE_DIR)
        load_settings()
        main(full_rebuild=bool(args), force_analysis=args == ["--rebuild-all"])
    elif args == ["--check"]:
        require_music_dir()
        sys.exit(check_artifacts())
    elif args in (["--help"], ["-h"]):
        print(USAGE)
    else:
        print(f"Unknown argument: {' '.join(args)}", file=sys.stderr)
        print(USAGE, file=sys.stderr)
        sys.exit(2)
