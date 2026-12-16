"""Locations and one-time, non-destructive migration of user-owned state."""
from pathlib import Path
import hashlib
import os
import re
import shutil
import tempfile
import sys


GROUPED_FOLDERS = ("config", "profiles/moods", "profiles/maps", "maps/current",
                   "maps/coordinates", "maps/import-backups", "analysis", "cache",
                   "exports", "logs")


def _reject_redirect(path):
    if path.is_symlink() or (os.name == "nt" and path.is_junction()):
        raise RuntimeError(f"Unsafe user data path: {path}")


def _validate_path(root, path):
    _reject_redirect(root)
    for part in path.relative_to(root).parts:
        root = root / part
        _reject_redirect(root)


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            h.update(block)
    return h.digest()


def _archive_legacy(base, target):
    """Move legacy files into a unique recovery folder without replacing anything."""
    candidates = [base / name for name in (".env", "data", "cache", "output")]
    present = [path for path in candidates if path.exists() or path.is_symlink()]
    if not present:
        return
    base_resolved = base.resolve()
    target_resolved = target.resolve()
    if target_resolved.parent != base_resolved:
        raise RuntimeError("User data directory must remain inside the project root")
    for path in present:
        _reject_redirect(path)
        if path.resolve().parent != base_resolved:
            raise RuntimeError(f"Cannot archive an unsafe legacy path: {path}")
    backups = target / "legacy_backup"
    _validate_path(target, backups)
    backups.mkdir(parents=True, exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="migration-", dir=backups))
    # Every move stays on the same volume. A later launch moves any remaining
    # source items to a fresh backup folder if a move fails or is interrupted.
    for path in present:
        os.rename(path, destination / path.name)


def _migrate_layout(base, target):
    """Copy legacy state to grouped locations, then atomically mark completion.

    Each destination is created without replacing an existing file. Legacy
    files remain as a recovery copy; cache and audio files are never touched.
    """
    marker = target / ".grouped-layout-v1"
    _validate_path(target, marker)
    mappings = (("data/coordinates", "maps/coordinates"),
                ("data/map-import-backups", "maps/import-backups"),
                ("data/mood_profiles", "profiles/moods"),
                ("data/map_profiles", "profiles/maps"),
                ("data/moods.json", "config/moods.json"),
                ("data/essentia_tags.json", "analysis/essentia_tags.json"),
                ("data/additions.json", "analysis/additions.json"),
                ("data/track-overrides.json", "analysis/track-overrides.json"),
                ("data/extra_sources.json", "analysis/extra_sources.json"),
                ("output", "maps/current"))
    for folder in GROUPED_FOLDERS:
        _validate_path(target, target / folder)
        (target / folder).mkdir(parents=True, exist_ok=True)
    if marker.is_file():
        return
    stage = Path(tempfile.mkdtemp(prefix=".grouped-migrate-", dir=target))
    try:
        items = []
        for source_name, destination_name in mappings:
            source, destination = target / source_name, target / destination_name
            _validate_path(target, source)
            if source.is_dir():
                for path in source.rglob("*"):
                    _reject_redirect(path)
                    if path.is_file():
                        items.append((path, destination / path.relative_to(source)))
            elif source.is_file():
                items.append((source, destination))
        for number, (source, destination) in enumerate(items):
            _validate_path(target, destination)
            copied = stage / str(number)
            shutil.copy2(source, copied)
            if _digest(source) != _digest(copied):
                raise RuntimeError(f"Grouped migration verification failed: {source}")
            if destination == target / "maps" / "current" / "explorer.html":
                data = copied.read_bytes()
                icons = (Path(base) / "app" / "frontend" / "templates" / "icons").resolve().as_uri().encode("ascii") + b"/"
                shell, separator, payload = data.partition(b"const DATA = ")
                shell = re.sub(rb'''((?:href|src)=["'])(?:\.\./){1,2}templates/icons/''',
                               lambda m: m[1] + icons, shell)
                copied.write_bytes(shell + separator + payload)
                # The launcher must still detect whether the template is newer.
                shutil.copystat(source, copied)
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.link(copied, destination)
            except FileExistsError:
                if _digest(copied) != _digest(destination):
                    raise RuntimeError(f"Grouped migration would overwrite a different file: {destination}")
            if _digest(copied) != _digest(destination):
                raise RuntimeError(f"Grouped migration verification failed: {destination}")
        complete = stage / "complete"
        complete.write_text("1\n", encoding="ascii")
        os.replace(complete, marker)
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def _storage_mode(mode=None, executable=None):
    if getattr(sys, "frozen", False):
        exe = Path(executable or sys.executable)
        if mode is None and (exe.parent / "release-manifest.json").is_file():
            return "installed"
        # Ignore inherited development settings in a distributed executable.
        return mode or ("portable" if os.environ.get("SOGRAVIS_STORAGE_MODE") == "portable"
                        else "installed")
    if mode is None and (os.environ.get("SOGRAVIS_SHARE_COPY") == "1"
                         or os.environ.get("SOGRAVIS_ONLINE_FULL") == "1"):
        return "share"
    return mode or os.environ.get("SOGRAVIS_STORAGE_MODE", "development")


def resolve_user_data(base, mode=None, executable=None):
    """Choose storage explicitly; never infer a mode from write permissions."""
    mode = _storage_mode(mode, executable)
    if mode in ("development", "project", "share"):
        return Path(base) / "user_data"
    if mode == "portable":
        location = Path(executable or (sys.executable if getattr(sys, "frozen", False) else Path(base) / "Sogravis.exe"))
        return location.resolve().parent / "user_data"
    if mode == "installed":
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            raise RuntimeError("LOCALAPPDATA is required for installed storage mode")
        return Path(local) / "Sogravis Map" / "user_data"
    raise ValueError("SOGRAVIS_STORAGE_MODE must be development, project, portable, or installed")


def prepare_user_data(base, mode=None, executable=None):
    """Copy existing state once, verify every byte, then publish the copy.

    Originals move into a recovery folder only after the verified copy is active.
    A failed or interrupted copy is never selected.
    """
    base = Path(base)
    target = resolve_user_data(base, mode, executable)
    selected = _storage_mode(mode, executable)
    config = target / "config" / ".env"
    _validate_path(target, config)
    example = base / "app" / "defaults" / "config.env.example"
    if selected == "share":
        for folder in GROUPED_FOLDERS:
            path = target / folder
            _validate_path(target, path)
            path.mkdir(parents=True, exist_ok=True)
        if not config.exists() and example.is_file():
            with tempfile.TemporaryDirectory(prefix=".config-", dir=config.parent) as work:
                copy = Path(work) / ".env"
                shutil.copyfile(example, copy)
                try:
                    os.link(copy, config)
                except FileExistsError:
                    pass
        return target
    if selected not in ("development", "project"):
        _migrate_layout(base, target)
        if not config.exists() and example.is_file():
            with tempfile.TemporaryDirectory(prefix=".config-", dir=config.parent) as work:
                copy = Path(work) / ".env"
                shutil.copyfile(example, copy)
                try:
                    os.link(copy, config)
                except FileExistsError:
                    pass
        return target
    marker = target / ".migration-complete"
    _validate_path(target, marker)
    if marker.is_file():
        _migrate_layout(base, target)
        _archive_legacy(base, target)
        return target
    if target.exists():
        raise RuntimeError("Incomplete user_data migration; preserve the folder and inspect it before retrying.")
    stage = Path(tempfile.mkdtemp(prefix=".sogravis-migrate-", dir=base))
    try:
        for name in ("data", "cache", "output"):
            source = base / name
            _reject_redirect(source)
            if source.is_dir():
                for path in source.rglob("*"):
                    _reject_redirect(path)
                shutil.copytree(source, stage / name)
                for path in source.rglob("*"):
                    if path.is_file() and _digest(path) != _digest(stage / name / path.relative_to(source)):
                        raise RuntimeError(f"Migration verification failed: {path}")
        config = stage / "config"
        config.mkdir(parents=True, exist_ok=True)
        legacy_config = base / ".env"
        _reject_redirect(legacy_config)
        source_config = legacy_config if legacy_config.is_file() else example
        if source_config.is_file():
            shutil.copy2(source_config, config / ".env")
            if _digest(source_config) != _digest(config / ".env"):
                raise RuntimeError("Migration verification failed for configuration")
        _migrate_layout(base, stage)
        (stage / ".migration-complete").write_text("1\n", encoding="ascii")
        os.replace(stage, target)
        _archive_legacy(base, target)
    except BaseException:
        shutil.rmtree(stage, ignore_errors=True)
        raise
    return target
