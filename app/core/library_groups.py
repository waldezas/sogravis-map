"""Persistent display groups and addition batches (independent of the embedding cache)."""
import json
import re
from pathlib import Path


def store(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def validate(groups):
    if not isinstance(groups, list) or not 1 <= len(groups) <= 50:
        raise ValueError("Define between 1 and 50 groups")
    ids, names = set(), set()
    for g in groups:
        if not isinstance(g, dict) or set(g) != {"id", "name", "color", "labels", "genres", "keywords"}:
            raise ValueError("Invalid group fields")
        i, n = g["id"], g["name"]
        if not isinstance(i, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", i) or i in ids:
            raise ValueError("Group IDs must be unique")
        if not isinstance(n, str) or not n.strip() or n != n.strip() or len(n) > 64 or any(c in n for c in ";\r\n") or n.casefold() in names | {"ungrouped", "title", "folder", "__proto__", "constructor", "prototype", "uncertain"}:
            raise ValueError("Use a unique group name without semicolons")
        ids.add(i)
        names.add(n.casefold())
        if not isinstance(g["color"], str) or not re.fullmatch("#[0-9a-fA-F]{6}", g["color"]):
            raise ValueError("Invalid group colour")
        labels = g["labels"]
        if not isinstance(labels, dict) or any(type(w) not in (int, float) or not 0 < w <= 1 for w in labels.values()):
            raise ValueError("Mood weights must be greater than zero and at most one")
        if any(not isinstance(g[k], list) for k in ("genres", "keywords")):
            raise ValueError("Expected lists of genres and keywords")
        terms = [*labels, *g["genres"], *g["keywords"]]
        if not terms or len(terms) > 256 or any(not isinstance(t, str) or not t.strip() or len(t) > 100 for t in terms):
            raise ValueError("Each group needs at least one valid matching rule")
    return groups


def keyword_match(group, path):
    return any(k.casefold() in Path(path).name.casefold() for k in group["keywords"])


def signals(group, record):
    yield from ((f"Mood: {t}", (record.get("moodtheme") or {}).get(t.lower(), 0) * w)
                for t, w in group["labels"].items())
    terms = {t.casefold() for t in group["genres"]}
    genres = [(record.get("genre") or "", record.get("genre_score") or 0)]
    genres += list(record.get("top_genres") or []) + list(record.get("top_styles") or [])
    for t, p in genres:
        if terms.intersection(t.casefold().split("---") + [t.casefold()]):
            yield f"Genre/style: {t}", float(p)


def score(group, record, path):
    return max((v for _, v in signals(group, record)), default=0.0)


def profile_dir(base, kind):
    if kind not in ("mood", "map"):
        raise ValueError("Unknown profile type")
    return base / "profiles" / ("moods" if kind == "mood" else "maps")


def profile_file(folder, name):
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,47}", name) or name != name.strip():
        raise ValueError("Use a profile name with 1–48 letters, numbers, spaces, dashes or underscores")
    if name.casefold() in {"default", "con", "prn", "aux", "nul", *(f"{p}{i}" for p in ("com","lpt") for i in range(10))}:
        raise ValueError("Choose another profile name")
    return folder / (name + ".json")


def map_profile_file(folder, name, max_length=48):
    """Resolve a Windows-safe map profile name without changing mood rules."""
    import unicodedata
    if isinstance(name, str) and len(name) > max_length:
        raise ValueError(f"Map profile names can be up to {max_length} characters.")
    if (not isinstance(name, str) or not name
            or name in (".", "..") or name[-1] in " ."
            or any(c in '<>:"/\\|?*' or unicodedata.category(c) == "Cc" for c in name)):
        raise ValueError(f"Use a valid Windows filename of 1–{max_length} characters")
    device = name.split(".", 1)[0].rstrip(" ").casefold()
    if (name.casefold() == "default" or device in {"con", "prn", "aux", "nul"}
            or re.fullmatch(r"(?:com|lpt)[0-9¹²³]", device)):
        raise ValueError("Choose another profile name")
    return folder / (name + ".json")


def map_settings(value):
    import math
    limits = {"k":(.01,30), "ox":(-100000,100000), "oy":(-100000,100000),
              "opacity":(0,1), "width":(280,10000), "recent":(0,5)}
    if not isinstance(value,dict) or set(value) != set(limits) | {"query","vocals","group","sort"}:
        raise ValueError("Invalid map settings")
    for key,(lo,hi) in limits.items():
        v=value[key]
        if type(v) not in (int,float) or not lo<=v<=hi or not math.isfinite(v):
            raise ValueError("Invalid map view value")
    if any(not isinstance(value[k],str) or len(value[k])>200 for k in ("query","vocals","group","sort")):
        raise ValueError("Invalid map filter")
    if value["vocals"] not in ("all","vocals","instrumental","new") or int(value["recent"])!=value["recent"]:
        raise ValueError("Invalid map filter")
    return value


def batches(previous, paths, relocations):
    """Keep all current paths, including baseline entries (batch zero)."""
    known = dict((previous or {}).get("paths", {}))
    seq = (previous or {}).get("sequence", 0)
    for old, new in relocations:
        if old in known:
            known[new] = known.pop(old)
    if previous is not None and any(p not in known for p in paths):
        seq += 1
    return {"sequence": seq, "paths": {p: known.get(p, seq) for p in paths}}


def track_ids(previous, paths, relocations):
    """Keep IDs on confirmed moves; a replacement at the old path is a different track."""
    from uuid import uuid4
    kept = dict(previous)
    for old, new in relocations:
        if old in kept:
            kept[new] = kept.pop(old)
    return {p: kept.get(p) or uuid4().hex for p in paths}
