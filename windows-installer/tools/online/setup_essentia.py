"""Recipient-only dedicated WSL bootstrap. Never unregister or modify other distros.

The receipt, registry registration and in-distro marker must agree before reuse.
An interrupted import without a marker is intentionally ambiguous and requires
manual investigation; it is never adopted or automatically unregistered.
"""
import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import winreg

SETUP_DIR = Path(__file__).resolve().parent
ROOT = SETUP_DIR.parents[1]
RUNTIME = ROOT / "user_data" / "runtime" / "essentia"
RECEIPT = RUNTIME / "wsl.json"
BASE_URL = "https://cdimage.ubuntu.com/ubuntu-base/releases/24.04/release/ubuntu-base-24.04.5-base-amd64.tar.gz"
BASE_HASH = "e77b6f10c2590cef872b33ee9f635a0e3fd1f57fb074c0e52b5c7f56147a0c86"
WSL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "wsl.exe")


def run(args, **kwargs):
    return subprocess.run(args, check=True, **kwargs)


def wsl(name, *args, capture=False):
    return run([WSL, "--distribution", name, "--user", "root", "--exec", *args],
               stdout=subprocess.PIPE if capture else None,
               stderr=subprocess.PIPE if capture else None).stdout


def sid():
    text = run([str(Path(WSL).with_name("whoami.exe")), "/user", "/fo", "csv", "/nh"], capture_output=True,
               text=True).stdout
    found = re.findall(r"S-1-(?:\d+-)+\d+", text)
    if len(found) != 1:
        raise RuntimeError("Cannot determine current Windows user SID")
    return found[0]


def registrations(name):
    result = []
    try:
        root = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Lxss")
    except FileNotFoundError:
        return result
    with root as key:
        for i in range(winreg.QueryInfoKey(key)[0]):
            with winreg.OpenKey(key, winreg.EnumKey(key, i)) as entry:
                try:
                    distro = winreg.QueryValueEx(entry, "DistributionName")[0]
                    if distro.casefold() == name.casefold():
                        result.append((winreg.QueryValueEx(entry, "BasePath")[0],
                                       winreg.QueryValueEx(entry, "Version")[0]))
                except FileNotFoundError:
                    continue
    return result


def canonical(path):
    return os.path.normcase(os.path.abspath(str(path).removeprefix("\\\\?\\")))


def no_redirect(path):
    for part in (path, *path.parents):
        try:
            attributes = part.lstat()
        except FileNotFoundError:
            continue
        if part.is_symlink() or getattr(attributes, "st_file_attributes", 0) & 0x400:
            raise RuntimeError(f"Refusing redirected setup path: {part}")
    return path


def check_registration(data):
    entries = registrations(data["name"])
    if len(entries) != 1 or canonical(entries[0][0]) != canonical(data["base_path"]) or entries[0][1] != 2:
        raise RuntimeError("WSL registration is missing, duplicated, not WSL2, or has an unexpected path; no changes made")


def save(data):
    tmp = no_redirect(RECEIPT.with_suffix(".tmp"))
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, RECEIPT)


def download(url, target, digest):
    no_redirect(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.is_file() and file_hash(target) == digest:
        return
    tmp = no_redirect(target.with_suffix(target.suffix + ".part"))
    h = hashlib.sha256()
    total = 0
    update = time.monotonic() + 15
    try:
        with urllib.request.urlopen(url, timeout=120) as response, tmp.open("wb") as out:
            if urllib.parse.urlparse(response.url).scheme != "https":
                raise RuntimeError("Refusing non-HTTPS download")
            for chunk in iter(lambda: response.read(1024 * 1024), b""):
                h.update(chunk)
                out.write(chunk)
                total += len(chunk)
                if time.monotonic() >= update:
                    print(f"[Setup] Still downloading {target.name}: {total // (1024**2):,} MiB", flush=True)
                    update = time.monotonic() + 15
        if h.hexdigest() != digest:
            raise RuntimeError("SHA-256 mismatch: " + url)
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


def file_hash(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def stage_assets():
    lock = json.loads((SETUP_DIR / "essentia-lock.json").read_text(encoding="utf-8"))
    stage = RUNTIME / "staging"
    lines = []
    for name, item in lock["wheels"].items():
        filename = item["file"]
        if Path(filename).name != filename or not re.fullmatch(r"[a-f0-9]{64}", item["sha256"]):
            raise RuntimeError("Invalid wheel lock")
        print("Fetching " + name, flush=True)
        with urllib.request.urlopen("https://pypi.org/pypi/{}/{}/json".format(name, item["version"]), timeout=60) as response:
            metadata = json.load(response)
        matches = [x for x in metadata["urls"] if x["filename"] == filename and x["digests"]["sha256"] == item["sha256"]]
        if len(matches) != 1 or urllib.parse.urlparse(matches[0]["url"]).netloc != "files.pythonhosted.org":
            raise RuntimeError("PyPI metadata does not match wheel lock")
        download(matches[0]["url"], stage / "wheels" / filename, item["sha256"])
        lines.append("{}=={} --hash=sha256:{}".format(name, item["version"], item["sha256"]))
    for name, digest in lock["models"].items():
        parts = name.split("/")
        if len(parts) < 2 or any(not re.fullmatch(r"[A-Za-z0-9_.-]+", x) or x in (".", "..") for x in parts):
            raise RuntimeError("Invalid model path")
        if parts[0] == "feature":
            url = "https://essentia.upf.edu/models/feature-extractors/discogs-effnet/" + "/".join(parts[1:])
        elif parts[0] == "heads":
            url = "https://essentia.upf.edu/models/classification-heads/" + "/".join(parts[1:])
        else:
            raise RuntimeError("Invalid model category")
        print("Fetching " + name, flush=True)
        download(url, stage / "models" / name, digest)
    no_redirect(stage / "requirements.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    for relative in ("app/__init__.py", "app/core/__init__.py", "app/core/paths.py",
                     "app/analysis/tagger/tag_essentia.py", "app/analysis/tagger/evidence_reuse.py"):
        target = no_redirect(stage / relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(no_redirect(ROOT / relative), target)
    shutil.copyfile(no_redirect(SETUP_DIR / "smoke_essentia.py"),
                    no_redirect(stage / "smoke_essentia.py"))
    return stage


def main(remove=False):
    if not Path(WSL).is_file():
        raise RuntimeError("WSL is unavailable. In an administrator terminal run: wsl --install --no-distribution; restart Windows and retry.")
    current_sid = sid()
    no_redirect(RECEIPT)
    if remove and not RECEIPT.exists():
        print("No Sogravis WSL receipt found. No distro was removed.")
        return
    RUNTIME.mkdir(parents=True, exist_ok=True)
    if RECEIPT.exists():
        data = json.loads(RECEIPT.read_text(encoding="utf-8"))
        if (data.get("schema") != 1 or data.get("phase") not in ("pending", "ready")
                or not re.fullmatch(r"SogravisEssentia-[0-9a-f]{32}", data.get("name", ""))
                or not re.fullmatch(r"[0-9a-f]{32}", data.get("token", ""))
                or data.get("sid") != current_sid
                or canonical(data.get("base_path", "")) != canonical(RUNTIME / "distro" / data["name"])):
            raise RuntimeError("Invalid or foreign WSL receipt; no changes made")
    else:
        name = "SogravisEssentia-" + secrets.token_hex(16)
        data = dict(schema=1, phase="pending", name=name, token=secrets.token_hex(16),
                    sid=current_sid, base_path=str(RUNTIME / "distro" / name))
        if registrations(name) or Path(data["base_path"]).exists():
            raise RuntimeError("Generated WSL identity already exists; no changes made")
        save(data)
    name = data["name"]
    no_redirect(Path(data["base_path"]))
    entries = registrations(name)
    if remove:
        check_registration(data)
        require_owner(data)
        run([WSL, "--unregister", name])
        RECEIPT.unlink()
        print("Removed the verified Sogravis WSL distro. Other distros, WSL and local app data were left in place.")
        return
    if not entries:
        if data["phase"] == "ready" or Path(data["base_path"]).exists():
            raise RuntimeError("Missing registration or interrupted import; inspect manually; no changes made")
        print("Downloading verified Ubuntu Base...", flush=True)
        archive = RUNTIME / "ubuntu-base.tar.gz"
        download(BASE_URL, archive, BASE_HASH)
        tar = no_redirect(RUNTIME / "ubuntu-base.tar")
        with gzip.open(archive, "rb") as source, tar.open("wb") as dest:
            shutil.copyfileobj(source, dest)
        install_dir = Path(data["base_path"])
        install_dir.mkdir(parents=True)
        print("Importing dedicated WSL2 distribution...", flush=True)
        try:
            run([WSL, "--import", name, data["base_path"], str(tar), "--version", "2"])
        except subprocess.CalledProcessError:
            if not registrations(name):
                try:
                    install_dir.rmdir()  # Retry only if the failed import left no files.
                except OSError:
                    pass
            raise
        check_registration(data)
        # Marker creation is restricted to this just-imported registration.
        wsl(name, "/bin/sh", "-c", 'umask 077; printf %s "$1" > /etc/sogravis-owner', "sh", data["token"])
        tar.unlink(missing_ok=True)
    check_registration(data)
    require_owner(data)
    if data["phase"] == "ready":
        wsl(name, "/bin/sh", "-c", 'test -d /opt/essentia-models && test -d /sogravis/app && su -s /bin/sh sogravis -c "cd /sogravis && /opt/essentia-venv/bin/python -B -c \\"import essentia.standard; import app.analysis.tagger.tag_essentia\\""')
        print("Essentia WSL is ready.", flush=True)
        return
    print("Preparing locked Essentia inputs...", flush=True)
    stage = stage_assets()
    stage_wsl = wsl(name, "wslpath", "-a", str(stage), capture=True).decode().strip()
    script_wsl = wsl(name, "wslpath", "-a", str(SETUP_DIR / "setup_essentia.sh"), capture=True).decode().strip()
    wsl(name, "/bin/sh", script_wsl, stage_wsl)
    data["phase"] = "ready"
    save(data)
    print("Essentia WSL is ready.", flush=True)


def require_owner(data):
    marker = wsl(data["name"], "/bin/cat", "/etc/sogravis-owner", capture=True).decode("ascii").strip()
    if marker != data["token"]:
        raise RuntimeError("WSL ownership marker mismatch; no changes made")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--remove", action="store_true", help="remove only the verified dedicated distro")
    args = parser.parse_args()
    try:
        main(remove=args.remove)
    except Exception as exc:
        print("Essentia setup failed: {}. If WSL is unavailable, run 'wsl --install --no-distribution' in an administrator terminal and restart.".format(exc), file=sys.stderr, flush=True)
        sys.exit(1)
