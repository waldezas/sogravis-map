"""Install and verify the online setup's pinned Windows runtime assets."""
import argparse
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from urllib.parse import quote, urlparse
from urllib.request import urlopen
import zipfile

SETUP_DIR = Path(__file__).resolve().parent
ROOT = SETUP_DIR.parents[1]
RUNTIME = ROOT / "user_data" / "runtime"
MODEL = RUNTIME / "models" / "clap"
FFMPEG = RUNTIME / "ffmpeg" / "ffmpeg.exe"
MARKER = RUNTIME / "ready.json"
LOCK = SETUP_DIR / "model-lock.json"
REQUIREMENTS = SETUP_DIR / "requirements.lock"


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def valid_hash(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-fA-F]{64}", value))


def load_lock():
    data = json.loads(LOCK.read_text(encoding="utf-8"))
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", data["model"]):
        raise ValueError("Invalid model identifier")
    if not re.fullmatch(r"[0-9a-f]{40}", data["revision"]):
        raise ValueError("Model revision must be a pinned commit")
    if not isinstance(data["files"], dict) or not data["files"]:
        raise ValueError("No model files in lock")
    for name, sha in data["files"].items():
        path = PurePosixPath(name)
        if (not name or "\\" in name or ":" in name or path.is_absolute()
                or any(part in ("", ".", "..") for part in name.split("/"))
                or not valid_hash(sha)):
            raise ValueError(f"Invalid locked model file: {name}")
    ff = data["ffmpeg"]
    if urlparse(ff["url"]).scheme != "https" or not valid_hash(ff["sha256"]):
        raise ValueError("Invalid FFmpeg lock")
    return data


def download(url, target, expected):
    if urlparse(url).scheme != "https":
        raise ValueError("HTTPS required")
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".part")
    try:
        with urlopen(url, timeout=120) as response, temporary.open("wb") as out:
            if urlparse(response.geturl()).scheme != "https":
                raise ValueError("HTTPS redirect required")
            update = time.monotonic() + 15
            total = 0
            for block in iter(lambda: response.read(1024 * 1024), b""):
                out.write(block)
                total += len(block)
                if time.monotonic() >= update:
                    print(f"[Setup] Still downloading {target.name}: {total // (1024**2):,} MiB", flush=True)
                    update = time.monotonic() + 15
        if digest(temporary) != expected.lower():
            raise ValueError(f"SHA-256 mismatch: {url}")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def verify_assets(data):
    for name, sha in data["files"].items():
        path = MODEL.joinpath(*name.split("/"))
        if not path.is_file() or digest(path) != sha.lower():
            raise ValueError(f"Missing or damaged model file: {name}")
    marker = json.loads(MARKER.read_text(encoding="utf-8"))
    if (marker["model_lock"] != digest(LOCK)
            or marker["requirements"] != digest(REQUIREMENTS)
            or not marker["ffmpeg"]
            or any(not (RUNTIME / "ffmpeg" / name).is_file()
                   or digest(RUNTIME / "ffmpeg" / name) != sha
                   for name, sha in marker["ffmpeg"].items())):
        raise ValueError("Runtime lock or FFmpeg changed")


def probe():
    if sys.version_info[:3] != (3, 13, 15):
        raise ValueError("Expected CPython 3.13.15")
    for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        match = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;\\]+)", line)
        if match and importlib.metadata.version(match.group(1)) != match.group(2):
            raise ValueError(f"Installed version differs from lock: {match.group(1)}")
    import tkinter
    import numpy
    import torch
    import transformers
    from transformers import ClapProcessor
    if torch.__version__ != "2.10.0+cpu":
        raise ValueError("Expected CPU-only torch 2.10.0+cpu")
    ClapProcessor.from_pretrained(str(MODEL), local_files_only=True)
    subprocess.run([str(FFMPEG), "-version"], check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Imports exercise native wheels and Tk without opening a window.
    _ = tkinter.Tcl(), numpy.__version__, torch.__version__, transformers.__version__


def offline_smoke():
    """Exercise local FFmpeg and CLAP in an isolated interpreter."""
    env = os.environ.copy()
    env["SOGRAVIS_ONLINE_FULL"] = "1"
    env["HF_HUB_OFFLINE"] = "1"
    env["TRANSFORMERS_OFFLINE"] = "1"
    code = (
        "import sys; "
        f"sys.path.insert(0, {str(ROOT)!r}); "
        "from app.backend.launcher import run_frozen_helper; "
        "assert run_frozen_helper('--sogravis-offline-smoke')"
    )
    print("[Setup] Testing offline audio and text embeddings...", flush=True)
    subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=ROOT,
                   env=env, check=True, timeout=600)


def install(data):
    MARKER.unlink(missing_ok=True)
    for name, sha in data["files"].items():
        path = MODEL.joinpath(*name.split("/"))
        if path.is_file() and digest(path) == sha.lower():
            continue
        url = "https://huggingface.co/{}/resolve/{}/{}".format(
            data["model"], data["revision"], quote(name, safe="/"))
        print(f"Downloading model file {name}", flush=True)
        download(url, path, sha)
    RUNTIME.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=RUNTIME) as temp:
        archive = Path(temp) / "ffmpeg.zip"
        print("Downloading FFmpeg", flush=True)
        download(data["ffmpeg"]["url"], archive, data["ffmpeg"]["sha256"])
        staging = Path(temp) / "ffmpeg"
        staging.mkdir()
        selected = set()
        with zipfile.ZipFile(archive) as zf:
            for entry in zf.infolist():
                name = PurePosixPath(entry.filename)
                if ("\\" in entry.filename or name.is_absolute() or ".." in name.parts
                        or ":" in entry.filename or stat.S_ISLNK(entry.external_attr >> 16)):
                    raise ValueError("Unsafe FFmpeg archive entry")
                if entry.is_dir():
                    continue
                if len(name.parts) == 3 and name.parts[1] == "bin" and (
                    name.name.lower() in {"ffmpeg.exe", "ffprobe.exe"} or
                    re.fullmatch(r"(?:avcodec|avdevice|avfilter|avformat|avutil|swresample|swscale)-\d+\.dll", name.name.lower())
                ):
                    dest = staging / name.name
                elif len(name.parts) >= 2 and re.match(r"(?i)(license|copying|notice|readme)", name.name):
                    dest = staging / "notices" / "-".join(name.parts[1:])
                else:
                    continue
                key = str(dest.relative_to(staging)).casefold()
                if key in selected or entry.file_size > 256 * 1024**2:
                    raise ValueError("Duplicate or oversized FFmpeg archive entry")
                selected.add(key)
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(entry) as src, dest.open("xb") as dst:
                    shutil.copyfileobj(src, dst)
        if ("ffmpeg.exe" not in selected
                or not any(name.endswith(".dll") for name in selected)
                or not any(re.match(r"(?i)notices[\\/](license|copying)", name) for name in selected)):
            raise ValueError("FFmpeg executable, shared libraries or license missing")
        FFMPEG.parent.mkdir(parents=True, exist_ok=True)
        for src in staging.rglob("*"):
            if src.is_file():
                dest = FFMPEG.parent / src.relative_to(staging)
                dest.parent.mkdir(parents=True, exist_ok=True)
                os.replace(src, dest)
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    probe()
    offline_smoke()
    marker = {"model_lock": digest(LOCK), "requirements": digest(REQUIREMENTS),
              "ffmpeg": {str(path.relative_to(FFMPEG.parent)): digest(path)
                         for path in FFMPEG.parent.rglob("*") if path.is_file()}}
    temp_marker = MARKER.with_suffix(".part")
    temp_marker.write_text(json.dumps(marker), encoding="utf-8")
    os.replace(temp_marker, MARKER)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--install", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        data = load_lock()
        if args.install:
            install(data)
        elif args.check:
            verify_assets(data)
            probe()
        else:
            parser.error("Specify --install or --check")
        print("Runtime assets and offline processor verified.")
        return 0
    except Exception as exc:
        print(f"Runtime not ready: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
