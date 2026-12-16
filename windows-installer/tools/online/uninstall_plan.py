"""Build a conservative, read-only removal plan for an online installation."""
import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import sys

from dotenv import dotenv_values
from dotenv.parser import parse_stream

SETUP = Path(__file__).absolute().parent
ROOT = SETUP.parents[1]
MANIFEST = "app/setup/installed-files.json"
OWNED = {
    "user_data/.grouped-layout-v1", "user_data/config/.env",
    "user_data/config/moods.json", "user_data/maps/current/clap_ranked.csv",
    "user_data/maps/current/explorer.html", "user_data/maps/coordinates/layout.json",
    "user_data/cache/embeddings.npz", "user_data/cache/embeddings.tmp.npz",
    "user_data/cache/clap-history.sqlite", "user_data/cache/clap-history.sqlite-journal",
    "user_data/cache/clap-history.sqlite-wal", "user_data/cache/clap-history.sqlite-shm",
    "user_data/analysis/essentia_tags.json", "user_data/analysis/additions.json",
    "user_data/analysis/track-overrides.json", "user_data/analysis/extra_sources.json",
}
STATE_DIRS = {"user_data", "user_data/config", "user_data/analysis", "user_data/cache",
              "user_data/maps", "user_data/maps/current", "user_data/maps/coordinates",
              "user_data/maps/import-backups", "user_data/profiles", "user_data/profiles/maps",
              "user_data/profiles/moods", "user_data/exports", "user_data/exports/maps",
              "user_data/logs"}


def reject_redirect(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
        raise ValueError("Redirected path: " + str(path))


def validate_chain(path):
    for item in (path, *path.parents):
        reject_redirect(item)


def overlap(a, b):
    a, b = (os.path.normcase(os.path.abspath(str(p))) for p in (a, b))
    try:
        return os.path.commonpath((a, b)) in (a, b)
    except ValueError:
        return False


def music_check(root):
    env = root / "user_data" / "config" / ".env"
    validate_chain(env)
    values = {}
    if env.exists():
        if not env.is_file():
            raise ValueError("Invalid music settings")
        with env.open(encoding="utf-8") as stream:
            bindings = list(parse_stream(stream))
        keys = [b.key for b in bindings if b.key in ("MUSIC_DIR", "EXTRA_MUSIC_DIRS")]
        if any(b.error for b in bindings) or len(keys) != len(set(keys)):
            raise ValueError("Ambiguous music settings")
        values = dotenv_values(env, interpolate=False)
        if any(values[key] is None for key in keys):
            raise ValueError("Ambiguous music settings")
    roots = [values.get("MUSIC_DIR") or ""]
    roots += (values.get("EXTRA_MUSIC_DIRS") or "").split(";")
    if "EXTRA_MUSIC_DIRS" not in values:
        legacy = root / "user_data/analysis/extra_sources.json"
        validate_chain(legacy)
        if legacy.exists():
            value = json.loads(legacy.read_text(encoding="utf-8"))
            value = value.get("folders") if isinstance(value, dict) else value
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise ValueError("Ambiguous legacy music settings")
            roots.extend(value)
    resolved_roots = []
    for value in roots:
        value = value.strip().strip('"').strip("'")
        if not value:
            continue
        path = Path(value)
        if "$" in value or "%" in value or not path.is_absolute():
            raise ValueError("Ambiguous music path")
        resolved = path.resolve()
        if overlap(path, root) or overlap(resolved, root.resolve()):
            raise ValueError("Music overlaps installation")
        resolved_roots.append(str(resolved))
    return resolved_roots


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate manifest key")
        result[key] = value
    return result


def safe_name(name):
    if not isinstance(name, str) or "\\" in name or ":" in name:
        return False
    parts = name.split("/")
    return (all(p and p not in (".", "..") and not p.endswith((" ", "."))
                and not any(ord(c) < 32 or c in '<>"|?*' for c in p) for p in parts)
            and str(PurePosixPath(name)) == name)


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def owned_data(relative, path):
    if relative in OWNED:
        return True
    parent = relative.rsplit("/", 1)[0]
    if path.suffix != ".json" or parent not in {
            "user_data/profiles/moods", "user_data/profiles/maps", "user_data/exports",
            "user_data/exports/maps"}:
        return False
    if path.stat().st_size > 64 * 1024 * 1024:
        return False
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, UnicodeError):
        return False
    if parent.endswith("/moods"):
        return isinstance(obj, list) and bool(obj) and all(
            isinstance(rule, dict) and {"id", "name", "labels"} <= rule.keys() for rule in obj)
    if parent == "user_data/profiles/maps":
        return isinstance(obj, dict) and set(obj) == {
            "k", "ox", "oy", "opacity", "width", "recent", "query", "vocals", "group", "sort"}
    return (isinstance(obj, dict) and obj.get("format") == "sogravis-portable-map-v1"
            and {"roots", "settings", "tracks"} <= obj.keys())


def plan(root, keep_data=False):
    root = Path(root).absolute()
    validate_chain(root)
    if not root.is_dir():
        raise ValueError("Invalid installation root")
    music_roots = music_check(root)
    manifest = root / MANIFEST
    validate_chain(manifest)
    obj = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(obj, dict) or set(obj) != {"schema", "files"} or type(obj["schema"]) is not int or obj["schema"] != 1 or not isinstance(obj["files"], dict):
        raise ValueError("Invalid manifest")
    seen = set()
    for name, value in obj["files"].items():
        if (not safe_name(name) or name.casefold() in seen
                or not (name.startswith("app/") or name in
                        ("Start-Sogravis.bat", "Uninstall-Sogravis.bat", "README.md"))
                or name.casefold() == MANIFEST.casefold()
                or not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)):
            raise ValueError("Invalid manifest entry")
        seen.add(name.casefold())

    files = {MANIFEST}
    dirs = set()
    # Scan without traversing links, even when preserving data. Runtime is handled
    # separately by the coordinator and is never included in this plan.
    for top in ("app", "user_data"):
        start = root / top
        reject_redirect(start)
        if not start.exists():
            continue
        if not start.is_dir():
            raise ValueError("Invalid managed directory")
        for current, children, names in os.walk(start, followlinks=False):
            current = Path(current)
            for name in children + names:
                path = current / name
                reject_redirect(path)
            if current == root / "user_data":
                children[:] = [n for n in children if n.casefold() != "runtime"]
            rel_dir = current.relative_to(root).as_posix()
            if not keep_data and rel_dir in STATE_DIRS:
                dirs.add(rel_dir)
            if top == "user_data" and not keep_data:
                for name in names:
                    path = current / name
                    rel = path.relative_to(root).as_posix()
                    if path.is_file() and owned_data(rel, path):
                        files.add(rel)
    for name, expected in obj["files"].items():
        path = root.joinpath(*name.split("/"))
        validate_chain(path)
        if path.is_file() and digest(path) == expected:
            files.add(name)
    for relative in files:
        dirs.update(str(parent) for parent in PurePosixPath(relative).parents if str(parent) != ".")
    return {"files": sorted(files), "dirs": sorted(dirs, key=lambda d: (-d.count("/"), d)),
            "music_roots": music_roots}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args()
    print(json.dumps(plan(ROOT, args.keep_data)))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print("Removal plan failed: " + str(exc), file=sys.stderr)
        sys.exit(1)
