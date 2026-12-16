"""Fail-closed validation before removing the verified dedicated WSL runtime."""
import hashlib
import json
import os
from pathlib import Path
import runpy
import sys

from dotenv import dotenv_values

SETUP = Path(__file__).absolute().parent
ROOT = SETUP.parents[1]
RUNTIME = ROOT / "user_data" / "runtime"
ALLOWED = {
    "ready.json", "python", "venv", "uv", "models", "ffmpeg", "temp",
    "uv-cache", "xdg-cache", "numba-cache", "hf-cache", "torch-cache",
    "essentia", "uv-download.zip",
}


def overlap(a, b):
    a, b = (os.path.normcase(os.path.abspath(str(p))) for p in (a, b))
    try:
        return os.path.commonpath((a, b)) in (a, b)
    except ValueError:
        return False


def validate():
    marker = json.loads((RUNTIME / "ready.json").read_text(encoding="utf-8"))
    locks = {"model_lock": "model-lock.json", "requirements": "requirements.lock"}
    if (not isinstance(marker, dict) or not marker.get("ffmpeg")
            or any(marker.get(key) != hashlib.sha256((SETUP / name).read_bytes()).hexdigest()
                   for key, name in locks.items())):
        raise ValueError("Missing or invalid runtime ownership marker")
    if not (RUNTIME / "essentia" / "wsl.json").is_file():
        raise ValueError("Missing Essentia ownership receipt; nothing was removed")
    unknown = {p.name for p in RUNTIME.iterdir()} - ALLOWED
    if unknown:
        raise ValueError(f"Unknown runtime entries: {sorted(unknown)}")
    env = ROOT / "user_data" / "config" / ".env"
    if env.exists():
        # Reject duplicate or malformed definitions rather than guessing which one is active.
        from dotenv.parser import parse_stream
        with env.open(encoding="utf-8") as stream:
            bindings = list(parse_stream(stream))
        if any(b.error for b in bindings):
            raise ValueError("Cannot safely parse music settings")
        keys = [b.key for b in bindings if b.key in ("MUSIC_DIR", "EXTRA_MUSIC_DIRS")]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate music settings are ambiguous")
        values = dotenv_values(env, interpolate=False)
        roots = [values.get("MUSIC_DIR") or ""]
        roots.extend((values.get("EXTRA_MUSIC_DIRS") or "").split(";"))
        for value in roots:
            value = value.strip().strip('"').strip("'")
            if not value:
                continue
            if "$" in value or "%" in value:
                raise ValueError("Music path contains an unresolved variable")
            path = Path(value)
            if not path.is_absolute():
                raise ValueError("Relative music path is ambiguous")
            if overlap(path, RUNTIME) or overlap(path.resolve(), RUNTIME.resolve()):
                raise ValueError(f"Music path overlaps runtime: {path}")


def main():
    validate()
    setup = runpy.run_path(str(SETUP / "setup_essentia.py"), run_name="sogravis_uninstall_essentia")
    setup["main"](remove=True)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"Uninstall validation failed: {exc}", file=sys.stderr)
        sys.exit(1)
