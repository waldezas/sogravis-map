"""Export a clean online Windows x64 setup ZIP, without user state."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import uuid
import zipfile

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
ONLINE_OUTPUT = HERE.parent / "installer-output"
REVISION = "8a2acdbf328883b3cc38b575179e5950cf2deeb4"
MODEL = "laion/larger_clap_music_and_speech"
MODEL_FILES = {
    "README.md": "c40fff2f59af24cb28125f4746b231bda3b74665041e7e06e8a69da21ffafc68",
    "config.json": "04733de73869ed861b469b275a0f31d04a7004f578234bcc3d080fd38da6c4db",
    "merges.txt": "1ce1664773c50f3e0cc8842619a93edc4624525b728b188a9e0be33b7726adc5",
    "model.safetensors": "d4e5cf6317c7521ca62c11b524f5646565310e040129fe35719cad661696d745",
    "preprocessor_config.json": "9739f58296aa6f9ac18008fd0150fb2649bc554985fbde86d0a4041c882ac753",
    "special_tokens_map.json": "06e405a36dfe4b9604f484f6a1e619af1a7f7d09e34a8555eb0b77b66318067f",
    "tokenizer.json": "dc239041d98de27ffc3975473a1a23e3db4c937b23c138c38bbc66588bd247e5",
    "tokenizer_config.json": "e2eb445cfdbf4711de620cbdf10478b0423950799e85652d9f28da47066ab86d",
    "vocab.json": "ed19656ea1707df69134c4af35c8ceda2cc9860bf2c3495026153a133670ab5e",
}
SOURCES = (
    "app/__init__.py", "app/core/__init__.py", "app/core/explorer.py",
    "app/core/library_groups.py", "app/core/paths.py", "app/core/portable_map.py",
    "app/core/user_paths.py", "app/backend/__init__.py", "app/backend/launcher.py",
    "app/backend/server.py",
)
ASSETS = (
    "app/defaults/Default.json", "app/defaults/config.env.example",
    "app/frontend/templates/explorer.html",
    "app/frontend/templates/support.html",
    "app/frontend/templates/icons/Sogravis Map - Name.png",
    "app/frontend/templates/icons/Sogravis Map Icon.ico",
    "app/frontend/templates/icons/Sogravis Map.png",
    "app/frontend/templates/icons/support.svg",
)
SECRET = re.compile(rb"(?i)(-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----|"
                    rb"\b(?:hf_|ghp_|github_pat_|sk-proj-|AKIA)[a-z0-9_-]{18,}|"
                    rb"(?:[a-z]:[\\/](?:users[\\/][^\\/]+[\\/]|projects[^\\/]*[\\/])|/home/[^/ \r\n]+/))")
STARTER = "Start-Sogravis.bat"
README = "README.md"
SETUP_DIR = "app/setup"
INSTALLED_FILES = f"{SETUP_DIR}/installed-files.json"
SETUP_FILES = ("start.ps1", "setup_runtime.py", "setup_essentia.py",
               "setup_essentia.sh", "smoke_essentia.py", "essentia-lock.json",
               "uninstall-launcher.txt", "uninstall.ps1", "uninstall_runtime.py",
               "uninstall_plan.py")
ESSENTIA_SOURCES = ("app/analysis/tagger/tag_essentia.py", "app/analysis/tagger/evidence_reuse.py")
FFMPEG_RELEASE = {
    "url": ("https://github.com/GyanD/codexffmpeg/releases/download/8.0.1/"
            "ffmpeg-8.0.1-full_build-shared.zip"),
    "sha256": "e4a40b46e3a3f3e5f2ed28352bd1fd6c733ae3808a8743682ef7f0d4e20c7d51",
}


def no_redirect(path):
    for current in (path, *path.parents):
        try:
            attrs = current.lstat()
        except FileNotFoundError:
            continue
        if current.is_symlink() or getattr(attrs, "st_file_attributes", 0) & 0x400:
            raise ValueError(f"Redirected path refused: {current}")
    return path


def directory(path):
    no_redirect(path)
    path.mkdir(parents=True, exist_ok=True)
    return path


def audit_source(path, data):
    if SECRET.search(data):
        raise ValueError(f"Private key, token or developer path indicator in {path}")


def online_files(root, packaging):
    # Enumerate individual inputs; never walk the checkout, the user's home, or
    # the work/output folders.
    for relative in (*SOURCES, *ASSETS, *ESSENTIA_SOURCES):
        path = no_redirect(root / relative)
        data = path.read_bytes()
        if path.suffix.lower() not in {".png", ".ico"}:
            audit_source(relative, data)
        if path.name == "config.env.example":
            settings = [line.strip() for line in data.decode("utf-8").splitlines()
                        if line.strip() and not line.lstrip().startswith("#")]
            if settings != ["MUSIC_DIR=", "EXTRA_MUSIC_DIRS=", f"CLAP_MODEL={MODEL}", "CLAP_CLIPS=6"]:
                raise ValueError("Default settings must contain only blank music roots and approved settings.")
        yield relative, data
    readme = no_redirect(root / README).read_bytes()
    audit_source(README, readme)
    yield README, readme
    for name in (STARTER, *SETUP_FILES):
        data = no_redirect(packaging / "online" / name).read_bytes()
        # The audit's case-insensitive token pattern also matches this
        # public variable name; mask only the exact PowerShell reference.
        audit_source(name, data.replace(b"$env:HF_HUB_DISABLE_TELEMETRY", b"$env:TELEMETRY_FLAG")
                          if name == "start.ps1" else data)
        yield name if name == STARTER else f"{SETUP_DIR}/{name}", data
    requirements = no_redirect(packaging / "windows-requirements.lock").read_bytes()
    audit_source("requirements.lock", requirements)
    yield f"{SETUP_DIR}/requirements.lock", requirements
    model_lock = {
        "model": MODEL, "revision": REVISION, "files": MODEL_FILES,
        "ffmpeg": FFMPEG_RELEASE,
    }
    yield f"{SETUP_DIR}/model-lock.json", json.dumps(model_lock, indent=2).encode("utf-8")


def export_online(root, packaging, output):
    directory(output)
    stem = "Sogravis-Map-Online-Setup"
    result = output / f"{stem}-{uuid.uuid4().hex[:12]}.zip"
    with tempfile.TemporaryDirectory(prefix=".export-", dir=output) as work:
        pending = Path(work) / result.name
        with zipfile.ZipFile(pending, "x", compression=zipfile.ZIP_DEFLATED) as archive:
            installed = {}
            for name, contents in online_files(root, packaging):
                archive.writestr(f"Sogravis Map/{name}", contents)
                installed[name] = hashlib.sha256(contents).hexdigest()
            installed["Uninstall-Sogravis.bat"] = installed[f"{SETUP_DIR}/uninstall-launcher.txt"]
            archive.writestr(f"Sogravis Map/{INSTALLED_FILES}",
                             json.dumps({"schema": 1, "files": installed}, indent=2) + "\n")
        with zipfile.ZipFile(pending) as archive:
            if archive.testzip() is not None:
                raise ValueError("Online setup ZIP failed integrity verification")
        os.rename(pending, result)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    started = time.monotonic()
    try:
        zip_path = export_online(ROOT, HERE, ONLINE_OUTPUT)
        with zip_path.open("rb") as stream:
            print(f"\nInstaller ZIP: {zip_path}"
                  f"\nSHA-256: {hashlib.file_digest(stream, 'sha256').hexdigest()}")
        print("Extract the whole ZIP on the recipient PC, then run Start-Sogravis.bat.")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        sys.exit(f"Online setup export failed: {exc}")
    finally:
        print(f"Total build time: {time.monotonic() - started:.1f} seconds")
