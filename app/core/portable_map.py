"""Versioned, data-only map transfer. Archive paths never control local writes."""
import base64
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import tempfile
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from pathlib import Path

import numpy as np

from app.core.library_groups import validate

MAX_UPLOAD = 64 * 1024 * 1024
SCHEMA = "sogravis-portable-map-v1"
HASH = re.compile(r"[a-f0-9]{64}\Z")
TRACK_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
STRINGS = ("essentia_mood", "essentia_genre", "essentia_styles",
           "essentia_instruments", "genre")
NUMBERS = ("best_z", "best_cos", "vocal_score", "vocal_cos")


def filename(track_count):
    return datetime.now().strftime(
        f"%Y%m%d_%H%M%S_({track_count} tracks)_Sogravis Map Coordinates.json")


def _require(ok, message="Invalid portable map data."):
    if not ok:
        raise ValueError(message)


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _text(value):
    return isinstance(value, str) and len(value) <= 32768 and "\x00" not in value


def _scores(value):
    return isinstance(value, dict) and len(value) <= 2048 and all(
        _text(key) and _number(score) for key, score in value.items())


def _encode(values):
    return base64.b64encode(np.asarray(values, dtype="<f4").tobytes()).decode("ascii")


def _vector(value, count):
    _require(isinstance(value, str) and len(value) == 4 * ((count * 4 + 2) // 3))
    result = np.frombuffer(base64.b64decode(value, validate=True), dtype="<f4")
    _require(result.size == count and np.isfinite(result).all(), "Invalid CLAP vector.")
    return result


def _digest(path):
    before = path.stat()
    with path.open("rb") as f:
        value = hashlib.file_digest(f, "sha256").hexdigest()
    after = path.stat()
    _require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns),
             "An audio file changed while it was being read. Try again.")
    return value, after


def _prompts(x):
    return [x.MOOD_PROMPTS[m] for m in x.MOODS] + [x.VOCAL_PROMPT, x.INSTR_PROMPT]


def _keys(x):
    config = json.dumps([x.CACHE_SCHEMA, x.MODEL_NAME, x.SR, x.CLIP_SEC, x.CLIP_COUNT])
    return config, json.dumps([config, _prompts(x)])


def make_archive(x, roots, snapshot=None, local_fast=False):
    """Snapshot the published map, verifying that each audio identity is current."""
    snapshot = snapshot if snapshot is not None else x.saved_map()
    cache = x.load_cache()
    evidence, meta = x.load_essentia(quiet=True)
    overrides_path = x.DATA_DIR / "track-overrides.json"
    overrides = json.loads(overrides_path.read_text(encoding="utf-8")) if overrides_path.is_file() else {}
    db = x.CACHE_DIR / "clap-history.sqlite"
    known, prompts = {}, None
    if db.is_file():
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
            tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "files" in tables:
                known = {p: (size, stamp, h) for p, size, stamp, h in
                         connection.execute("SELECT path,size,stamp,hash FROM files")}
            if "prompts" in tables:
                row = connection.execute("SELECT matrix FROM prompts WHERE config=?", (_keys(x)[1],)).fetchone()
                if row:
                    prompts = _encode(np.frombuffer(row[0], dtype=np.float32))
    records = []
    for row in snapshot["tracks"]:
        path = Path(row["path"])
        stamp, size, vector = cache.get(str(path), (None, None, None))
        _require(vector is not None, "The map and CLAP cache differ. Update Map before exporting.")
        hint = known.get(str(path))
        try:
            stat = path.stat()
            if (local_fast and hint is not None and hint[:2] == (stat.st_size, stat.st_mtime_ns)
                    and isinstance(hint[2], str) and HASH.fullmatch(hint[2])
                    and any(x.inside(str(path.resolve(strict=True)), root) for root in roots)):
                digest = hint[2]
            else:
                digest, stat = _digest(path)
            _require((stat.st_size, stat.st_mtime_ns) == (size, stamp),
                     "An audio file changed. Update Map before exporting.")
            _require(hint is None or hint[:2] != (size, stamp) or hint[2] == digest,
                     "A mapped audio file changed. Update Map before exporting.")
        except FileNotFoundError:
            _require(hint is not None and hint[:2] == (size, stamp),
                     "A missing track has no recorded identity. Reconnect its folder before exporting.")
            digest = hint[2]
        tag = evidence.get(x.evidence_key(str(path), roots[0])) if row["source"] == "essentia" else None
        _require(row["source"] != "essentia" or
                 (isinstance(tag, dict) and tag.get("sha256", digest) == digest
                  and tag.get("size", size) == size and
                  abs(tag.get("mtime", stamp / 1e9) - stamp / 1e9) < 1e-5),
                 "The map and Essentia evidence differ. Update Map before exporting.")
        track = {k: v for k, v in row.items() if k not in {"path", "url", "folder", "title"}}
        track["override"] = overrides.get(row["trackId"], row.get("override", {}))
        records.append(dict(path=str(path), size=size, sha256=digest, track=track, evidence=tag,
                            vector=_encode(vector)))
    bundle = dict(format=SCHEMA, roots=list(roots), settings=x.layout_settings(),
                  groups=snapshot["groups"], zones=snapshot.get("zones", []),
                  evidence_meta=meta, prompts=prompts, tracks=records)
    raw = json.dumps(bundle, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    _require(len(raw) <= MAX_UPLOAD, "The map is too large for a portable JSON file (64 MB limit).")
    return raw


def _record(value):
    _require(isinstance(value, dict))
    for field in ("duration", "patches", "mood_score", "genre_score", "voice_score"):
        _require(field not in value or _number(value[field]), "Invalid Essentia evidence.")
    for field in ("genre", "mood"):
        _require(field not in value or _text(value[field]), "Invalid Essentia evidence.")
    for field in ("moodtheme", "genres", "styles", "instruments", "voice"):
        _require(field not in value or _scores(value[field]), "Invalid Essentia evidence.")
        top = value.get("top_" + field, [])
        _require(isinstance(top, list) and len(top) <= 2048 and all(
            isinstance(pair, list) and len(pair) == 2 and _text(pair[0]) and _number(pair[1])
            for pair in top), "Invalid Essentia evidence.")


def read_archive(body, x):
    _require(0 < len(body) <= MAX_UPLOAD, "Choose a Sogravis Map JSON file under 64 MB.")
    try:
        bundle = json.loads(body)
    except (ValueError, RecursionError, OverflowError) as exc:
        raise ValueError("Invalid Sogravis Map JSON file.") from exc
    _require(isinstance(bundle, dict) and bundle.get("format") == SCHEMA, "Unsupported map archive format.")
    roots, tracks, meta = (bundle.get(k) for k in ("roots", "tracks", "evidence_meta"))
    _require(isinstance(roots, list) and 1 <= len(roots) <= 1000 and
             all(_text(r) and r for r in roots) and isinstance(tracks, list) and
             2 <= len(tracks) <= 100000 and isinstance(meta, dict))
    _require(isinstance(bundle.get("settings"), dict), "Missing CLAP settings.")
    names = {g["name"] for g in validate(bundle.get("groups"))}
    ids, paths = set(), set()
    for item in tracks:
        _require(isinstance(item, dict))
        path, size, digest, row, evidence, vector = (item.get(k) for k in
                                                    ("path", "size", "sha256", "track", "evidence", "vector"))
        _require(_text(path) and path and os.path.normcase(os.path.normpath(path)) not in paths and
                 type(size) is int and size > 0 and
                 isinstance(digest, str) and HASH.fullmatch(digest) and isinstance(row, dict))
        ident = row.get("trackId")
        _require(isinstance(ident, str) and TRACK_ID.fullmatch(ident) and ident not in ids)
        paths.add(os.path.normcase(os.path.normpath(path)))
        ids.add(ident)
        tags = row.get("tags")
        _require(isinstance(tags, list) and tags and all(
            isinstance(t, str) and (t in names or t == "Ungrouped") for t in tags) and
            row.get("best_tag") == tags[0] and row.get("source") in ("essentia", "clap") and
            row.get("vocals") in ("vocals", "instrumental"))
        _require(all(_text(row.get(k)) for k in STRINGS) and all(_number(row.get(k)) for k in NUMBERS) and
                 all(_number(row.get(k)) and 0 <= row[k] <= 1 for k in ("x", "y")) and
                 all(_scores(row.get(k)) and set(row[k]) == names for k in ("z", "cos")) and
                 _scores(row.get("presetScores", {})) and type(row.get("addition_age")) is int and
                 0 <= row["addition_age"] <= 1000000)
        override = row.get("override")
        _require(isinstance(override, dict) and set(override) <= {"userVocal", "userGroup"} and
                 all(_text(v) for v in override.values()))
        if row["source"] == "essentia":
            _record(evidence)
            _require(all(_number(row.get(k)) and 0 <= row[k] <= 1 for k in
                         ("confidence", "voice_prob", "essentia_genre_score", "essentia_confidence")))
        else:
            _require(evidence is None and row.get("confidence") is None and row.get("voice_prob") is None and
                     row.get("essentia_genre_score") == "" and row.get("essentia_confidence") == "")
        _vector(vector, 512)
    if bundle.get("prompts") is not None:
        _vector(bundle["prompts"], len(_prompts(x)) * 512)
    return bundle


def _local_matches(x, bundle, roots):
    """Use locally recorded identities only when every original path is unchanged."""
    db = x.CACHE_DIR / "clap-history.sqlite"
    if not db.is_file():
        return None
    try:
        with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as connection:
            known = {os.path.normcase(os.path.normpath(p)): (size, stamp, digest)
                     for p, size, stamp, digest in connection.execute("SELECT path,size,stamp,hash FROM files")}
        matches, seen = [], set()
        for item in bundle["tracks"]:
            raw = Path(item["path"])
            if not raw.is_absolute():
                return None
            path = raw.resolve(strict=True)
            key = os.path.normcase(str(path))
            if (key in seen or key != os.path.normcase(os.path.normpath(str(raw))) or
                    not any(x.inside(str(path), root) for root in roots) or not path.is_file()):
                return None
            stat = path.stat()
            if known.get(key) != (stat.st_size, stat.st_mtime_ns, item["sha256"]) or stat.st_size != item["size"]:
                return None
            seen.add(key)
            matches.append((item, path, stat))
        return matches
    except (OSError, ValueError, sqlite3.Error, TypeError):
        return None


def find_matches(x, bundle, roots):
    """Match across the union of selected roots; never guess ambiguous copies."""
    archive, local = defaultdict(list), defaultdict(list)
    for item in bundle["tracks"]:
        archive[item["sha256"]].append(item)
    sizes = {item["size"] for item in bundle["tracks"]}
    seen = set()
    candidates = x.scan_sources(roots=[(root, "") for root in roots])
    for text in candidates:
        try:
            path = Path(text).resolve(strict=True)
            key = os.path.normcase(str(path))
            if key in seen or not any(x.inside(str(path), root) for root in roots):
                continue
            seen.add(key)
            if path.stat().st_size not in sizes:
                continue
            digest, stat = _digest(path)
        except OSError:
            continue
        if digest in archive:
            local[digest].append((path, stat))
    matches = []
    for digest, old in archive.items():
        new = local[digest]
        by_path = {os.path.normcase(os.path.normpath(item["path"])): item for item in old}
        used = set()
        others = []
        for path, stat in new:
            exact = by_path.get(os.path.normcase(str(path)))
            if exact is not None and exact["size"] == stat.st_size:
                matches.append((exact, path, stat))
                used.add(exact["path"])
            else:
                others.append((path, stat))
        remaining = [item for item in old if item["path"] not in used]
        if len(remaining) == len(others) == 1 and remaining[0]["size"] == others[0][1].st_size:
            matches.append((remaining[0], *others[0]))
    return matches


def _store(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False), encoding="utf-8")


def _publish(targets, backup):
    """Snapshot before commit; restore previous bytes if any replace fails."""
    backup.mkdir(parents=True)
    saved = {}
    for target in targets:
        if target.exists():
            saved[target] = backup / f"{len(saved):02d}-{target.name}"
            shutil.copy2(target, saved[target])
    _store(backup / "manifest.json", {p.name: str(target) for target, p in saved.items()})
    committed = []
    try:
        for target, staged in targets.items():
            target.parent.mkdir(parents=True, exist_ok=True)
            os.replace(staged, target)
            committed.append(target)
    except OSError:
        for target in reversed(committed):
            if target in saved:
                restore = targets[target]
                shutil.copy2(saved[target], restore)
                os.replace(restore, target)
            else:
                target.unlink()
        raise


def install(x, bundle, roots, env_path, api, local_fast=False):
    """Prepare all artifacts first, then install only verified track matches."""
    matches = _local_matches(x, bundle, roots) if local_fast else None
    if matches is None:
        matches = find_matches(x, bundle, roots)
    _require(len(matches) >= 2, f"Only {len(matches)} tracks matched. Choose folders containing at least two identical files.")
    # The archive's definitions describe its source map, not this PC's profile.
    groups = x.group_config()
    names = [g["name"] for g in groups]
    group_ids = {g["id"] for g in groups}
    tracks, evidence = [], {}
    compatible = bundle["settings"] == x.layout_settings()
    history = {"sequence": max(item["track"]["addition_age"] for item in bundle["tracks"]), "paths": {}, "ids": {}}
    overrides = {}
    tagged_history = {}
    for item in bundle["tracks"]:
        if item["evidence"] is not None:
            tagged_history.setdefault(item["sha256"], dict(item["evidence"], sha256=item["sha256"]))
    labels = [(root, Path(root).name or root) for root in roots]
    for item, path, stat in matches:
        src = item["track"]
        row = {k: src[k] for k in (*STRINGS, *NUMBERS, "trackId", "x", "y", "vocals", "source",
                                   "voice_prob", "confidence", "essentia_genre_score", "essentia_confidence",
                                   "tags", "best_tag", "z", "cos", "override", "addition_age")}
        row["override"] = dict(row["override"])
        if row["override"].get("userGroup") not in group_ids:
            row["override"].pop("userGroup", None)
        if "presetScores" in src:
            row["presetScores"] = src["presetScores"]
        text = str(path)
        row.update(title=path.stem, path=text, url=path.as_uri(), folder=x.folder_for(text, labels),
                   filename_genre=x.filename_genre(text), christmas_keyword=int(x.has_christmas_keyword(text)),
                   new_since_scan=0)
        tracks.append(row)
        overrides[row["trackId"]] = row["override"]
        history["ids"][text] = row["trackId"]
        age = row["addition_age"]
        history["paths"][text] = history["sequence"] - age + 1 if age else 0
        if item["evidence"] is not None:
            evidence[x.evidence_key(text, roots[0])] = dict(
                item["evidence"], sha256=item["sha256"], mtime=stat.st_mtime, size=stat.st_size)
    # Path-dependent rules may change after a rename or a partial import.
    x.apply_mood_rules(groups, tracks, evidence, music_dir=roots[0])
    x.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".import-", dir=x.DATA_DIR) as stage_name:
        stage = Path(stage_name)
        targets = {}

        def staged(target):
            file = stage / f"{len(targets):02d}-{target.name}"
            targets[target] = file
            return file

        x.write_csv(names, tracks, target=staged(x.OUT_CSV))
        x.write_html(names, tracks, groups, evidence, target=staged(x.OUT_HTML), api=api)
        _store(staged(x.LAYOUT_STATE), x.layout_state_payload(tracks))
        _store(staged(x.DATA_DIR / "additions.json"), history)
        _store(staged(x.DATA_DIR / "track-overrides.json"), {k: v for k, v in overrides.items() if v})
        _store(staged(x.TAGS_JSON), dict(
            meta=dict(bundle["evidence_meta"], tracks=len(evidence), partial=False),
            tracks=evidence, history=tagged_history))
        vectors = [(_vector(item["vector"], 512), str(path), stat)
                   for item, path, stat in matches] if compatible else []
        with staged(x.CACHE).open("wb") as file:
            np.savez(file, paths=np.array([p for _, p, _ in vectors], dtype=str),
                     mtimes=np.array([s.st_mtime_ns for _, _, s in vectors], dtype=np.int64),
                     sizes=np.array([s.st_size for _, _, s in vectors], dtype=np.int64),
                     embs=np.array([v for v, _, _ in vectors], dtype=np.float32).reshape(-1, 512),
                     model=x.MODEL_NAME, sr=x.SR, clip_sec=x.CLIP_SEC, clip_count=x.CLIP_COUNT,
                     schema=x.CACHE_SCHEMA)
        db = staged(x.CACHE_DIR / "clap-history.sqlite")
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute("CREATE TABLE vectors (config TEXT, hash TEXT, vector BLOB, PRIMARY KEY(config,hash))")
            connection.execute("CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER, stamp INTEGER, hash TEXT)")
            connection.execute("CREATE TABLE prompts (config TEXT PRIMARY KEY, matrix BLOB)")
            if compatible:
                config, prompt_key = _keys(x)
                connection.executemany("INSERT OR IGNORE INTO vectors VALUES(?,?,?)", (
                    (config, item["sha256"], _vector(item["vector"], 512).tobytes()) for item in bundle["tracks"]))
                connection.executemany("INSERT INTO files VALUES(?,?,?,?)", (
                    (str(path), stat.st_size, stat.st_mtime_ns, item["sha256"]) for item, path, stat in matches))
                if bundle["prompts"] is not None:
                    connection.execute("INSERT INTO prompts VALUES(?,?)", (
                        prompt_key, _vector(bundle["prompts"], len(_prompts(x)) * 512).tobytes()))
        env = staged(env_path)
        if env_path.is_file():
            shutil.copy2(env_path, env)
        x.write_env_music_dir(roots[0], env_path=env)
        x.write_env_key(x.EXTRA_KEY, ";".join(roots[1:]), env_path=env)
        # Abort rather than attach imported analysis to a file changed during preparation.
        for _item, path, stat in matches:
            current = path.stat()
            _require((current.st_size, current.st_mtime_ns) == (stat.st_size, stat.st_mtime_ns),
                     "An audio file changed during import. Try again.")
        backup = x.MAP_BACKUP_DIR / datetime.now().strftime("%Y-%m-%d_%H%M%S_%f")
        _publish(targets, backup)
    return {"matched": len(matches), "unmatched": len(bundle["tracks"]) - len(matches),
            "compatible": compatible, "backup": backup.name}
