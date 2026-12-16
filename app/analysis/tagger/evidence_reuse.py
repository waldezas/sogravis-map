"""Conservative reuse of Essentia evidence when tracks change folders."""
from collections import defaultdict
import ntpath


def reuse_relocated(tracks, current):
    """Copy evidence only for unique, unchanged files.

    current maps evidence keys to (size, mtime). Existing records must carry
    both fields; older records without a verified size are not guessed.
    """
    old_index = defaultdict(list)
    new_index = defaultdict(list)
    for key, record in tracks.items():
        if isinstance(record, dict) and isinstance(record.get("size"), int):
            old_index[(ntpath.basename(key.replace("/", "\\")).casefold(),
                       record["size"])].append(key)
    for key, (size, _mtime) in current.items():
        new_index[(ntpath.basename(key.replace("/", "\\")).casefold(), size)].append(key)

    reused = 0
    for identity, destinations in new_index.items():
        sources = old_index.get(identity, [])
        if len(sources) != 1 or len(destinations) != 1:
            continue
        old_key, new_key = sources[0], destinations[0]
        if new_key in tracks or old_key == new_key:
            continue
        size, mtime = current[new_key]
        record = tracks[old_key]
        if record.get("mtime") != mtime:
            continue
        tracks[new_key] = dict(record, size=size, mtime=mtime)
        reused += 1
    return reused
