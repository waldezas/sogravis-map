"""Local helper server: select a track in Explorer, rescan, add folders, exit.

Binds 127.0.0.1 only. `POST /api/reveal` resolves the requested path, requires it
to be a file that is both listed in the CSV and physically inside MUSIC_DIR (or a
folder the user registered in `.env`), then selects it through the shell API. A
junction or `..` that resolves elsewhere is refused. Nothing here writes inside
MUSIC_DIR or an extra folder: the map's settings may rewrite `MUSIC_DIR` and
`EXTRA_MUSIC_DIRS` in `.env` (atomic, other keys kept), and a scan writes only
`user_data/maps/current/`, `user_data/cache/` and `user_data/analysis/`.

The map itself stays a `file://` page (so audio keeps playing) and calls this
server cross-origin, which is why the handlers send permissive CORS headers and
accept a `text/plain` JSON body (no preflight). The settings dialog lives in the
map; `/` only carries a one-line "server is running" note.
"""
import csv
import json
import os
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from app.core import explorer as X, library_groups, portable_map
from app.core.paths import PROJECT_ROOT

BASE_DIR = PROJECT_ROOT

APP_ID = "music-explorer"   # /api/status marker: the map refuses to trust a stranger

_MPG123_COMMENT_DIAGNOSTIC = re.compile(
    r"\[[A-Za-z]:\\(?:[^\\\]\r\n]+\\)*mpg123\\"
    r"(?:[^\\\]\r\n]+\\)*src\\libmpg123\\id3\.c:"
    r"process_comment\(\):[0-9]+\] error: No comment text / valid description\?"
)

PICKER_TEMPLATE = (
    "import tkinter as tk\n"
    "from tkinter import filedialog\n"
    "r = tk.Tk()\n"
    "r.withdraw()\n"
    "r.attributes('-topmost', True)\n"
    "p = filedialog.askdirectory(title='%s', initialdir=%s)\n"
    "r.destroy()\n"
    "print(p or '')\n"
)


def index_page(port):
    """Not a control panel - just proof the server is up and how to get the map."""
    html = (
        "<!doctype html><meta charset='utf-8'><title>Music Explorer</title>"
        "<body style=\"font:14px/1.6 system-ui,'Segoe UI',sans-serif;"
        "background:#0d1117;color:#e6edf3;padding:28px\">"
        "<h1 style='font-size:18px;margin:0 0 8px'>Music Explorer server</h1>"
        f"<p style='color:#8b97a8'>Listening on 127.0.0.1:{port}. The map is a "
        "local file and stays one, so audio keeps playing.</p>"
        "<p>Open <code>user_data/maps/current/explorer.html</code>, or just double-click "
        "its launcher.</p></body>"
    )
    return html.encode("utf-8")


def load_allowed(csv_path=None):
    """Resolved, case-normalised paths of every track the CSV lists."""
    path = Path(csv_path or X.OUT_CSV)
    if not path.exists():
        return set()
    try:
        with open(path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.DictReader(f))
    except Exception:
        return set()
    out = set()
    for row in rows:
        raw = (row.get("path") or "").strip()
        if not raw:
            continue
        out.add(os.path.normcase(str(Path(raw).resolve(strict=False))))
    return out


def valid_reveal_path(candidate, allowed, roots):
    """(resolved path, "") when safe, else (None, reason).

    A path is revealable only when it is: absolute, an existing file, listed in
    the CSV, and inside MUSIC_DIR or a registered extra folder *after* resolving
    `..`, junctions and symlinks. `resolve(strict=True)` is the security boundary.
    """
    if not isinstance(candidate, str) or not candidate.strip():
        return None, "empty path"
    if "\x00" in candidate:
        return None, "invalid character"
    if isinstance(roots, (str, Path)):
        roots = [str(roots)]
    try:
        raw = Path(candidate)
        if not raw.is_absolute():
            return None, "not absolute"
        real = raw.resolve(strict=True)
    except (OSError, ValueError):
        return None, "missing or unresolvable"
    if not real.is_file():
        return None, "not a file"
    key = os.path.normcase(str(real))
    if key not in allowed:
        return None, "not in the current map"
    inside = False
    for root in roots:
        try:
            base = Path(root).resolve(strict=True)
            if os.path.normcase(os.path.commonpath([str(real), str(base)])) == \
                    os.path.normcase(str(base)):
                inside = True
                break
        except (OSError, ValueError):
            continue
    if not inside:
        return None, "outside the library"
    return str(real), ""


def _hdrop_payload(paths):
    """Build a Unicode DROPFILES payload for the predefined CF_HDROP format."""
    header = struct.pack("<IiiII", 20, 0, 0, 0, 1)
    names = ("\0".join(paths) + "\0\0").encode("utf-16le")
    return header + names


def copy_files_to_clipboard(paths):
    """Put existing file paths on the Windows shell clipboard as CF_HDROP."""
    if os.name != "nt":
        raise OSError("Windows file clipboard is unavailable")
    if not isinstance(paths, (list, tuple)) or not paths:
        raise ValueError("Select at least one track")

    import ctypes
    from ctypes import wintypes

    payload = _hdrop_payload(paths)
    copy_effect = (1).to_bytes(4, "little")  # DROPEFFECT_COPY

    kernel32 = ctypes.windll.kernel32
    user32 = ctypes.windll.user32
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = ctypes.c_void_p
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [ctypes.c_void_p]
    kernel32.GlobalFree.restype = ctypes.c_void_p
    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, ctypes.c_void_p]
    user32.SetClipboardData.restype = ctypes.c_void_p
    user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterClipboardFormatW.restype = wintypes.UINT

    def allocate(data):
        handle = kernel32.GlobalAlloc(0x0002 | 0x0040, len(data))  # MOVEABLE | ZEROINIT
        if not handle:
            raise OSError("Could not allocate Windows clipboard data")
        pointer = kernel32.GlobalLock(handle)
        if not pointer:
            kernel32.GlobalFree(handle)
            raise OSError("Could not lock Windows clipboard data")
        try:
            ctypes.memmove(pointer, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        return handle

    file_handle = allocate(payload)
    effect_handle = allocate(copy_effect)
    clipboard_open = False
    try:
        for _ in range(10):
            if user32.OpenClipboard(None):
                clipboard_open = True
                break
            time.sleep(0.05)
        if not clipboard_open:
            raise OSError("Windows clipboard is busy")
        if not user32.EmptyClipboard():
            raise OSError("Could not clear the Windows clipboard")
        if not user32.SetClipboardData(15, file_handle):  # CF_HDROP
            raise OSError("Could not copy tracks to the Windows clipboard")
        file_handle = None  # The system owns the handle after SetClipboardData.
        effect_format = user32.RegisterClipboardFormatW("Preferred DropEffect")
        if effect_format and user32.SetClipboardData(effect_format, effect_handle):
            effect_handle = None
    finally:
        if clipboard_open:
            user32.CloseClipboard()
        if file_handle:
            kernel32.GlobalFree(file_handle)
        if effect_handle:
            kernel32.GlobalFree(effect_handle)
    return True


def reveal_in_explorer(path):
    """Open Explorer with the file selected. Never writes, never executes it."""
    return _shell_reveal(path)


def _shell_reveal(path):
    """Select the file through the shell API; return True when it worked.

    `explorer.exe /select,<path>` is a command-line string, so a path with
    spaces has to be quoted - and quoting the whole `/select,...` token makes
    Explorer treat it as one unknown file name and open a default folder such
    as Documents. `SHOpenFolderAndSelectItems` takes a PIDL instead: no quoting,
    no parsing, and it reports an HRESULT so a failure is visible.
    """
    if os.name != "nt":
        return False
    import ctypes
    from ctypes import wintypes

    ole32 = ctypes.windll.ole32
    shell32 = ctypes.windll.shell32
    shell32.SHParseDisplayName.argtypes = [
        wintypes.LPCWSTR, wintypes.LPVOID, ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_ulong, ctypes.POINTER(ctypes.c_ulong)]
    shell32.SHParseDisplayName.restype = ctypes.c_long
    shell32.SHOpenFolderAndSelectItems.argtypes = [
        ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_ulong]
    shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long

    ole32.CoInitialize(None)
    try:
        pidl = ctypes.c_void_p()
        attrs = ctypes.c_ulong(0)
        hr = shell32.SHParseDisplayName(path, None, ctypes.byref(pidl), 0,
                                        ctypes.byref(attrs))
        if hr != 0 or not pidl.value:
            # The path did not resolve to a shell item. Do NOT fall back to a
            # command line here: with a bad path Explorer just opens Documents.
            return False
        try:
            # A single item: its full PIDL goes in pidlFolder with cidl = 0.
            hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
        finally:
            ole32.CoTaskMemFree(pidl)
        if hr != 0 and not _reveal_fallback(path):
            return False
        _bring_to_front(os.path.dirname(path))
        return True
    finally:
        ole32.CoUninitialize()


def _folder_windows(name, user32=None):
    """Visible Explorer windows whose title contains `name` (case-insensitive)."""
    import ctypes
    from ctypes import wintypes
    user32 = user32 or ctypes.windll.user32
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    found = []
    want = (name or "").lower()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        cls = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(hwnd, cls, 64)
        if cls.value != "CabinetWClass":
            return True
        title = ctypes.create_unicode_buffer(512)
        user32.GetWindowTextW(hwnd, title, 512)
        if want in title.value.lower():
            found.append(hwnd)
        return True

    user32.EnumWindows(visit, 0)
    return found


def _activate_window(hwnd, user32=None, kernel32=None):
    """Restore a window and raise it even when called from a background thread."""
    import ctypes
    from ctypes import wintypes

    user32 = user32 or ctypes.windll.user32
    kernel32 = kernel32 or ctypes.windll.kernel32
    prototypes = (
        (user32.GetForegroundWindow, [], wintypes.HWND),
        (user32.GetWindowThreadProcessId, [wintypes.HWND, ctypes.c_void_p], wintypes.DWORD),
        (user32.AttachThreadInput, [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL], wintypes.BOOL),
        (user32.ShowWindow, [wintypes.HWND, ctypes.c_int], wintypes.BOOL),
        (user32.SetWindowPos, [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_int, wintypes.UINT], wintypes.BOOL),
        (user32.BringWindowToTop, [wintypes.HWND], wintypes.BOOL),
        (user32.SetForegroundWindow, [wintypes.HWND], wintypes.BOOL),
        (user32.SetActiveWindow, [wintypes.HWND], wintypes.HWND),
        (kernel32.GetCurrentThreadId, [], wintypes.DWORD),
    )
    for function, args, result in prototypes:
        try:
            function.argtypes = args
            function.restype = result
        except (AttributeError, TypeError):
            pass

    current = kernel32.GetCurrentThreadId()
    foreground = user32.GetForegroundWindow()
    threads = []
    for window in (foreground, hwnd):
        if window:
            thread_id = user32.GetWindowThreadProcessId(window, None)
            if thread_id and thread_id != current and thread_id not in threads:
                threads.append(thread_id)
    attached = []
    try:
        for thread_id in threads:
            try:
                if user32.AttachThreadInput(current, thread_id, True):
                    attached.append(thread_id)
            except Exception:
                pass
        user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        # Raise in z-order as well as requesting foreground activation.
        user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0043)  # NOSIZE|NOMOVE|SHOWWINDOW
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        user32.SetActiveWindow(hwnd)
        return user32.GetForegroundWindow() == hwnd
    finally:
        for thread_id in reversed(attached):
            try:
                user32.AttachThreadInput(current, thread_id, False)
            except Exception:
                pass


def _bring_to_front(folder, tries=15, delay=0.1):
    """Raise the Explorer window showing `folder` above other windows.

    `SHOpenFolderAndSelectItems` does not focus its window when one is already
    open (or when Windows decides not to steal focus), so the map's window could
    stay buried. Retry briefly: a folder that was closed opens fresh, and the
    title only appears once the shell has created the window.
    """
    if os.name != "nt":
        return False
    import ctypes
    import time

    user32 = ctypes.windll.user32
    name = os.path.basename((folder or "").rstrip("\\/"))
    if not name:
        return False
    for _ in range(tries):
        for hwnd in _folder_windows(name, user32):
            user32.AllowSetForegroundWindow(-1)     # ASFW_ANY
            if _activate_window(hwnd, user32):
                return True
        time.sleep(delay)
    return False


def reveal_command(path):
    """Fallback command line: quote the path, never the `/select,` prefix."""
    return f'explorer.exe /select,"{path}"'


def _reveal_fallback(path):
    try:
        subprocess.Popen(reveal_command(path), close_fds=True)
        return True
    except Exception:
        return False


def pick_folder(initial="", title="Choose a folder"):
    """Native Windows folder picker in a child process; "" when cancelled.

    A child process keeps Tk out of the request thread, and the console window
    that would flash is suppressed. `initial` opens the picker at the folder
    already in use, so changing the library starts where the old one was; the
    dialog is topmost so it is not hidden behind the browser.
    """
    if getattr(sys, "frozen", False):
        command = [sys.executable, "--sogravis-pick-folder", title, str(initial or "")]
    else:
        script = PICKER_TEMPLATE % (title.replace("'", "\\'"),
                                    repr(str(initial)) if initial else "None")
        command = [sys.executable, "-c", script]
    try:
        done = subprocess.run(
            command,
            capture_output=True, text=True, timeout=600,
            encoding="utf-8" if getattr(sys, "frozen", False) else None,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return ""
    return (done.stdout or "").strip().splitlines()[-1] if done.stdout.strip() else ""


AUTO = object()   # "work this out from the machine" for the injectable commands


def wsl_path(path):
    """Windows path -> `/mnt/<drive>/...` for WSL (no-op for a POSIX path)."""
    text = str(path)
    drive, _, rest = text.partition(":")
    if len(drive) != 1 or not rest:
        return text.replace("\\", "/")
    posix = rest.lstrip("\\/").replace("\\", "/")
    return f"/mnt/{drive.lower()}/{posix}"


def _windows_tool(name):
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / name)


def _current_user_sid():
    try:
        result = subprocess.run([_windows_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"],
                                capture_output=True, text=True, check=True, timeout=10)
        return next(csv.reader([result.stdout.strip()]))[1]
    except (OSError, subprocess.SubprocessError, IndexError, csv.Error, StopIteration):
        return None


def _installed_wsl_receipt():
    if not getattr(sys, "frozen", False) and os.environ.get("SOGRAVIS_ONLINE_FULL") == "1":
        root = X.USER_DATA / "runtime" / "essentia"
    else:
        local = os.environ.get("LOCALAPPDATA")
        if not local:
            return None
        root = Path(local) / "Sogravis Map" / "installer"
    try:
        receipt = json.loads((root / "wsl.json").read_text(encoding="utf-8"))
        name, token = receipt["name"], receipt["token"]
        sid = _current_user_sid()
        if (type(receipt["schema"]) is not int or receipt["schema"] != 1 or receipt["phase"] != "ready"
                or not isinstance(name, str) or not re.fullmatch(r"SogravisEssentia-[0-9a-f]{32}", name)
                or not isinstance(token, str) or not re.fullmatch(r"[0-9a-f]{32}", token)
                or not sid or receipt["sid"] != sid
                or Path(receipt["base_path"]).resolve() != (root / "distro" / name).resolve()):
            return None
        return receipt
    except (OSError, ValueError, KeyError, TypeError, RuntimeError):
        return None


def _wsl_registration_matches(receipt):
    """Avoid running or stopping a replacement distro with the same name."""
    if os.name != "nt":
        return False
    import winreg
    matches = []
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Lxss") as registrations:
            for index in range(winreg.QueryInfoKey(registrations)[0]):
                with winreg.OpenKey(registrations, winreg.EnumKey(registrations, index)) as key:
                    try:
                        name, _ = winreg.QueryValueEx(key, "DistributionName")
                        if name.casefold() != receipt["name"].casefold():
                            continue
                        base, _ = winreg.QueryValueEx(key, "BasePath")
                        version, _ = winreg.QueryValueEx(key, "Version")
                        matches.append((os.path.normcase(os.path.normpath(base.removeprefix("\\\\?\\"))), version))
                    except FileNotFoundError:
                        continue
    except (OSError, AttributeError, TypeError):
        return False
    expected = os.path.normcase(os.path.normpath(receipt["base_path"]))
    return matches == [(expected, 2)]


def tagger_command():
    """The Essentia label pass inside WSL, or None when WSL is not installed.

    Essentia has no Windows wheels, so the labels are made by the WSL script.
    It reads MUSIC_DIR and EXTRA_MUSIC_DIRS from `.env` itself and skips files
    whose (path, mtime) it already has, so a Scan over an unchanged library
    costs only the model load.
    """
    if getattr(sys, "frozen", False) or os.environ.get("SOGRAVIS_ONLINE_FULL") == "1":
        receipt = _installed_wsl_receipt()
        wsl = _windows_tool("wsl.exe")
        if not receipt or not os.path.isfile(wsl) or not _wsl_registration_matches(receipt):
            return None
        distro = receipt["name"]
        python = ("/usr/local/bin/python" if getattr(sys, "frozen", False)
                  else "/opt/essentia-venv/bin/python")
        return [wsl, "--distribution", distro, "--user", "sogravis", "--cd", "/sogravis",
                "--exec", python, "-B", "-m", "app.analysis.tagger.tag_essentia",
                "--quiet", "--models", "/opt/essentia-models", "--user-data", wsl_path(X.USER_DATA)]
    if os.environ.get("SOGRAVIS_SHARE_COPY") == "1":
        return None
    wsl = shutil.which("wsl")
    if not wsl:
        return None
    repo = wsl_path(BASE_DIR)
    line = (f"cd {shlex.quote(repo)} && ~/.venvs/essentia/bin/python "
            "-m app.analysis.tagger.tag_essentia --quiet --user-data "
            + shlex.quote(wsl_path(X.USER_DATA)))
    return [wsl, "--", "bash", "-lc", line]


def _local_import_folder(hint):
    """Resolve a local path hint without following unconfigured UNC paths."""
    path = Path(hint)
    if not path.is_absolute():
        return None
    if os.name == "nt":
        # An imported JSON should not cause automatic network lookups.
        if not re.fullmatch(r"[A-Za-z]:", path.drive):
            return None
        import ctypes
        if ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(path.anchor)) == 4:
            return None
    try:
        folder = path.resolve(strict=True)
        return str(folder) if folder.is_dir() else None
    except (OSError, ValueError, RuntimeError):
        return None


class Config:
    DRIFT_TTL = 15.0     # seconds a "library changed?" answer is reused

    def __init__(self, port, allowed=None, opener=reveal_in_explorer, idle_seconds=300,
                 music_dir=None, picker=pick_folder, scan_cmd=None, tagger_cmd=AUTO):
        self.port = port
        self.allowed = allowed if allowed is not None else load_allowed()
        self.opener = opener
        self.picker = picker
        self.music_dir = music_dir or X.MUSIC_DIR
        self.env_path = X.ENV_PATH       # MUSIC_DIR + EXTRA_MUSIC_DIRS live here
        self.idle_seconds = idle_seconds
        self.state = "idle"
        self.error = ""
        self.summary = ""
        self.scan_unchanged = False
        self.log = []
        self.scanned_at = 0.0
        self.last_hit = time.monotonic()
        self.exit = threading.Event()
        self.lock = threading.RLock()
        self.active_posts = 0
        self.proc = None
        self.stopped = False
        self.stage = ""      # "tagger" or "scan" while a Scan is running
        self.scan_cmd = scan_cmd or ([sys.executable, "--sogravis-scan"]
                                     if getattr(sys, "frozen", False)
                                     else [sys.executable, "-m", "app.core.explorer"])
        self.csv_path = X.OUT_CSV          # what a "has the library changed?" reads
        self._auto_tagger = tagger_cmd is AUTO
        self.tagger_cmd = tagger_command() if self._auto_tagger else tagger_cmd
        self.opener_target = lambda what: None
        self._drift, self._drift_at = False, 0.0
        self._missing_tags, self._coverage_at = 0, 0.0
        self._unapplied_tags = 0
        self.update_requires_rebuild = False
        self.repair_rebuild = False
        self.progress = {}
        self.durations = {}
        self.tag_share = 0
        self.override_path = X.DATA_DIR / "track-overrides.json"
        self.map_transfer = None

    def begin_stage(self, name):
        self.stage = name
        self.stage_start = time.monotonic()
        self.progress = {"label": "Preparing tagger" if name == "tagger" else "Preparing map",
                         "percent": 0 if name == "tagger" else self.tag_share, "eta": self.durations.get(name)}

    def progress_line(self, line):
        match = re.fullmatch(r"(TAG_PROGRESS|MAP_PROGRESS) (\d+)/(\d+)(?: (.*))?", line)
        if not match:
            return
        kind, done, total, detail = match.groups()
        done, total = int(done), int(total)
        if not total or done > total:
            return
        ratio = done / total
        elapsed = time.monotonic() - self.stage_start
        eta = self.durations.get(self.stage)
        eta = max(0, eta-elapsed) if eta else None
        if ratio > 0 and kind == "TAG_PROGRESS":
            eta = elapsed*(1-ratio)/ratio
        elif ratio > 0 and eta is None:
            eta = elapsed*(1-ratio)/ratio
        start, span = (0,self.tag_share) if kind == "TAG_PROGRESS" else (self.tag_share,100-self.tag_share)
        percent = max(self.progress["percent"], min(99, round(start + span*ratio)))
        self.progress = {"percent": percent, "eta": round(eta) if eta is not None else None,
                         "label": detail or (f"Checking tags: {done} of {total} tracks" if kind == "TAG_PROGRESS" else "Building map")}


    # ---- state ----
    def add_log(self, lines):
        with self.lock:
            self.log.extend(lines)
            self.log = self.log[-80:]
        self.summary = next((ln for ln in reversed(lines) if ln.startswith("Library:")),
                            self.summary)

    def sources(self):
        try:
            return list(X.load_extra_sources(path=self.env_path, quiet=True))
        except Exception:
            return []

    def configured_sources(self):
        """All configured extras, including paths that are currently missing."""
        raw = X.read_env_value(X.EXTRA_KEY, env_path=self.env_path)
        if raw is None:
            return self.sources()
        paths = []
        for item in X.parse_extra_dirs(raw):
            path = Path(os.path.expandvars(item)).expanduser()
            try:
                value = str(path.resolve())
            except (OSError, ValueError):
                value = os.path.abspath(str(path))
            if os.path.normcase(value) not in {os.path.normcase(p) for p in paths}:
                paths.append(value)
        return paths

    def save_configured_sources(self, paths):
        X.write_env_key(X.EXTRA_KEY, ";".join(paths), env_path=self.env_path)

    def refresh(self):
        """Re-read the allow-list and roots after a scan or a source edit."""
        self.allowed = load_allowed()

    def stages(self, full_rebuild=False, force_analysis=False):
        """What a Scan runs, in order: Essentia labels, then the CLAP map.

        Both stages are subprocesses so Stop is real. The tagger is optional:
        on a machine without WSL the scan is CLAP-only instead of failing.
        """
        out = []
        if self.tagger_cmd:
            tagger = list(self.tagger_cmd)
            if force_analysis:
                if len(tagger) >= 2 and tagger[-2] == "-lc":
                    tagger[-1] += " --force"
                else:
                    tagger.append("--force")
            out.append(("tagger", tagger))
        scan_cmd = list(self.scan_cmd)
        if force_analysis:
            scan_cmd.append("--rebuild-all")
        elif full_rebuild:
            scan_cmd.append("--rebuild-layout")
        out.append(("scan", scan_cmd))
        return out

    def start_scan(self, groups=None, full_rebuild=False, force_analysis=False):
        with self.lock:
            return self._start_scan(groups, full_rebuild or force_analysis, force_analysis)

    def _start_scan(self, groups, full_rebuild=False, force_analysis=False):
        if self.state == "scanning":
            return False
        started_at = time.monotonic()
        action = "Rebuild" if full_rebuild else "Update" if groups is not None else "Scan"
        self.scan_unchanged = False
        self.repair_rebuild = False
        roots = [self.music_dir] + self.sources()
        if not any(os.path.isdir(root) for root in roots):
            self.state = "error"
            self.error = ("No configured music folder is available. Use Edit in the "
                          "Control Panel to choose its new location.")
            self.summary = ""
            self.refresh()
            return False
        scan_roots = [(root, "library" if i == 0 else "extra") for i, root in enumerate(roots)]
        paths = X.scan_sources(roots=scan_roots)
        audio_count = len(paths)
        if audio_count < 2:
            self.state = "error"
            self.error = (f"Need at least 2 supported audio files in the configured "
                          f"folders (found {audio_count}). Use Edit to choose the "
                          "correct library folder.")
            self.summary = ""
            self.refresh()
            return False
        repair_tags = apply_tags = False
        if not full_rebuild:
            repair_tags, apply_tags = self.tag_update(paths)
        if groups is None and not full_rebuild and not (repair_tags or apply_tags) and X.map_matches_library(scan_roots):
            self.scan_unchanged = True
            self.state = "idle"
            self.error = ""
            self.summary = f"Library: unchanged ({audio_count} tracks)"
            self.progress = {"percent": 100, "eta": 0, "label": "Map unchanged"}
            self.refresh()
            self.log_total_time(action, started_at)
            return True
        if groups is not None:
            library_groups.store(X.MOODS_PATH, groups)
        needs_tagging = full_rebuild or repair_tags
        strict_essentia = X.essentia_required()
        if needs_tagging and strict_essentia and self._auto_tagger:
            self.tagger_cmd = tagger_command()
        if needs_tagging and strict_essentia and not self.tagger_cmd:
            self.state = "error"
            self.error = X.ESSENTIA_SETUP_ERROR
            self.summary = ""
            return False
        self.repair_rebuild = repair_tags or apply_tags
        self.state = "scanning"
        self.error = ""
        self.summary = ""      # never show the previous run's "scan stopped"
        self.stopped = False
        self.stage = ""
        if apply_tags:
            stages = [("scan", [*self.scan_cmd, "--rebuild-layout"])]
        else:
            stages = (self.stages(full_rebuild or repair_tags, force_analysis) if needs_tagging
                      else [("scan", self.scan_cmd)])
        # Freeze the allocation for this run: the stage transition cannot move it backwards.
        self.tag_share = 70 if len(stages)>1 else 0
        try:
            # Spawn here, not in the worker: `stop_scan` must never race a scan
            # that is "running" but has no process handle yet.
            self.begin_stage(stages[0][0])
            self.proc = self._spawn(stages[0][1])
        except Exception as e:
            self.state = "error"
            self.error = (f"Essentia could not start: {e}. {X.essentia_setup_hint()}"
                          if stages[0][0] == "tagger" and X.essentia_required() else str(e))
            self.proc = None
            return False
        threading.Thread(target=self._scan_worker, args=(stages, action, started_at), daemon=True).start()
        return True

    def essentia_coverage(self, paths):
        """Count missing or stale records by exact current path and file stats."""
        try:
            data = json.loads(X.TAGS_JSON.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
        tracks = data.get("tracks") if isinstance(data, dict) else None
        meta = data.get("meta") if isinstance(data, dict) else None
        tracks = tracks if isinstance(tracks, dict) else {}
        missing = 0
        for path in paths:
            record = tracks.get(X.evidence_key(path, self.music_dir))
            size, stamp = X.inspect(path)
            if (size is None or not isinstance(record, dict) or record.get("size") != size
                    or type(record.get("mtime")) not in (int, float)
                    or not abs(record["mtime"] - stamp / 1e9) < 1e-5):
                missing += 1
        return isinstance(meta, dict) and meta.get("partial") is True, missing

    def _mapped_tag_rows(self):
        try:
            with self.csv_path.open(newline="", encoding="utf-8-sig") as f:
                return [(row["path"], row.get("tag_source")) for row in csv.DictReader(f) if row.get("path")]
        except (OSError, ValueError, csv.Error):
            return []

    def tag_update(self, paths, rows=None, coverage=None):
        """Decide whether to repair missing analysis or apply tags already on disk."""
        if rows is None:
            rows = self._mapped_tag_rows()
        current = {os.path.normcase(os.path.abspath(path)): path for path in paths}
        published = {os.path.normcase(os.path.abspath(path)): source for path, source in rows}
        if current.keys() < published.keys() and self._remaining_audio_unchanged(current):
            return False, False
        partial, missing = coverage if coverage is not None else self.essentia_coverage(paths)
        repair = partial or missing > 0
        apply = not repair and any(published.get(path) == "clap" for path in current)
        return repair, apply

    def _remaining_audio_unchanged(self, current):
        """A missing Essentia record alone is no evidence that surviving audio changed."""
        cached = {os.path.normcase(os.path.abspath(path)): entry[:2]
                  for path, entry in X.load_cache().items()}
        try:
            published_at = self.csv_path.stat().st_mtime_ns
        except OSError:
            return False
        for key, path in current.items():
            size, stamp = X.inspect(path)
            if size is None or (cached[key] != (stamp, size) if key in cached else stamp > published_at):
                return False
        return True

    def mapped_tracks_missing_tags(self):
        """Read-only status; never launches analysis as a side effect."""
        if self.state == "scanning":
            return 0, 0
        now = time.monotonic()
        if not self._coverage_at or now - self._coverage_at > self.DRIFT_TTL:
            rows = self._mapped_tag_rows()
            roots = [(root, "library" if i == 0 else "extra")
                     for i, root in enumerate([self.music_dir] + self.sources())]
            paths = X.scan_sources(roots=roots)
            coverage = self.essentia_coverage(paths)
            _, self._missing_tags = coverage
            self._unapplied_tags = 0 if self._missing_tags else sum(source == "clap" for _, source in rows)
            self.update_requires_rebuild = len(paths) >= 2 and any(self.tag_update(paths, rows, coverage))
            self._coverage_at = now
        return self._missing_tags, self._unapplied_tags

    def _spawn(self, cmd):
        env = dict(os.environ)
        env.update({
            "EXPLORER_API": f"http://127.0.0.1:{self.port}",
            "PYTHONUNBUFFERED": "1",
            "PYTHONIOENCODING": "utf-8",
            # The server may have changed these in .env after it started.
            # Explicit values prevent an inherited stale environment from
            # making explorer.py/tagger scan the previous library.
            "MUSIC_DIR": self.music_dir,
            "EXTRA_MUSIC_DIRS": ";".join(self.sources()),
        })
        # WSL only imports explicitly shared Windows environment variables.
        if os.name == "nt":
            keys = ("MUSIC_DIR", "EXTRA_MUSIC_DIRS")
            shared = [item for item in env.get("WSLENV", "").split(":")
                      if item and item.split("/", 1)[0].upper() not in keys]
            env["WSLENV"] = ":".join([*shared, *(key + "/u" for key in keys)])
        return subprocess.Popen(
            list(cmd), cwd=BASE_DIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", env=env)

    def _next_stage(self, name, cmd):
        """Start the next stage unless the user stopped between stages.

        The check and the spawn happen under one lock, which `stop_scan` also
        takes: a stop either lands before this stage exists (and it is never
        started) or after (and its handle is there to terminate).
        """
        with self.lock:
            if self.stopped:
                return "stopped"
            try:
                self.begin_stage(name)
                self.proc = self._spawn(cmd)
                return "ok"
            except Exception as e:
                self.error = f"could not start the {name} step: {e}"
                self.state = "error"
                self.log.append(self.error)
                self.log = self.log[-80:]
                return "error"

    def stop_scan(self):
        """Terminate whichever stage is running. True when there was one.

        The scan is a subprocess, so this is a real stop rather than a flag the
        worker checks later. It writes nothing itself: output, cache and the
        evidence file are only replaced at the end of their own stage, so a
        stopped scan leaves the last artifacts in place and the next scan
        rebuilds from the cache.
        """
        if self.state != "scanning":
            return False
        with self.lock:
            if self.stage == "import":
                return False
            self.stopped = True
            proc = self.proc
            if (self.stage == "tagger"
                    and (getattr(sys, "frozen", False) or os.environ.get("SOGRAVIS_ONLINE_FULL") == "1")
                    and self.tagger_cmd and len(self.tagger_cmd) > 2
                    and self.tagger_cmd[1] == "--distribution"):
                try:
                    receipt = _installed_wsl_receipt()
                    if (not receipt or receipt["name"] != self.tagger_cmd[2]
                            or not _wsl_registration_matches(receipt)):
                        raise RuntimeError("WSL ownership receipt is missing or changed")
                    owner = subprocess.run(
                        [self.tagger_cmd[0], "--distribution", receipt["name"], "--user", "root",
                         "--exec", "cat", "/etc/sogravis-owner"],
                        capture_output=True, text=True, timeout=30, check=True)
                    if owner.stdout.strip() != receipt["token"]:
                        raise RuntimeError("WSL ownership marker does not match")
                    subprocess.run([self.tagger_cmd[0], "--terminate", self.tagger_cmd[2]],
                                   capture_output=True, timeout=30, check=True)
                except (OSError, subprocess.SubprocessError, RuntimeError) as e:
                    self.stopped = False
                    self.error = f"Could not stop Essentia: {e}"
                    return False
            if proc is not None:
                try:
                    proc.terminate()
                except Exception:
                    pass
        return True

    def log_total_time(self, action, started_at):
        minutes, seconds = divmod(round(time.monotonic() - started_at), 60)
        hours, minutes = divmod(minutes, 60)
        parts = [f"{value} {unit}{'' if value == 1 else 's'}"
                 for value, unit in ((hours, "hour"), (minutes, "minute"), (seconds, "second"))
                 if value or unit == "second"]
        line = f"{action} Total Time: {' '.join(parts)}"
        self.add_log([line])
        print(line, flush=True)

    def _scan_worker(self, stages, action, started_at):
        """Run the stages in order, keeping the log and the state honest."""
        cached_tags = cached_vectors = False
        try:
            for i, (name, cmd) in enumerate(stages):
                if i and self._next_stage(name, cmd) != "ok":
                    break
                proc = self.proc
                lines = []
                with proc.stdout as stream:
                    for line in stream:
                        if _MPG123_COMMENT_DIAGNOSTIC.fullmatch(line.rstrip("\r\n")):
                            continue
                        line = line.strip()
                        if not line:
                            continue
                        print(line, flush=True)
                        if line.startswith(("TAG_PROGRESS ", "MAP_PROGRESS ")):
                            self.progress_line(line)
                        else:
                            if name == "tagger" and re.match(r"Tagged 0, \d+ cached, 0 skipped", line):
                                cached_tags = True
                            if name == "scan" and line.startswith("Embedded 0 new tracks,"):
                                cached_vectors = True
                            if line.startswith("Library:"):
                                self.summary = line
                            lines = (lines + [line])[-12:]
                rc = proc.wait()
                if rc == 0 and not self.stopped:
                    self.durations[name] = round(time.monotonic()-self.stage_start, 1)
                self.proc = None
                with self.lock:
                    self.log.extend(lines[-8:])
                    self.log = self.log[-80:]
                if name == "scan":
                    self.summary = next(
                        (ln for ln in reversed(lines) if ln.startswith("Library:")),
                        self.summary)
                if self.stopped:
                    break
                if rc != 0:
                    if name == "tagger" and X.essentia_required():
                        self.state = "error"
                        self.error = f"Essentia tagger failed (exit code {rc}). {X.essentia_setup_hint()}"
                        return
                    if name == "scan":
                        self.state = "error"
                        self.error = next(
                            (ln for ln in reversed(lines)
                             if "Saved coordinates" in ln or ln.startswith("ERROR:")),
                            "")
                        if not self.error:
                            missing = next((ln for ln in reversed(lines)
                                            if ln.startswith("ModuleNotFoundError:")), "")
                            if missing:
                                cause = missing.split(": ", 1)[-1]
                                self.error = (f"Audio analysis could not start: {cause}. "
                                              "Restart Sogravis, then retry Smart Rebuild.")
                            else:
                                cause = next((ln for ln in reversed(lines)
                                              if re.match(r"^[A-Za-z]+(?:Error|Exception):", ln)), "")
                                self.error = (f"Map build failed: {cause}" if cause
                                              else f"Map build failed (exit code {rc}). Check the terminal log.")
                        return
                    self.add_log([f"Essentia tagger exited {rc} - using CLAP labels "
                                  "for anything it missed."])
            if self.stopped:
                self.state = "idle"
                self.summary = "scan stopped"
                self.add_log(["Scan stopped by user - the last map is unchanged."])
            elif self.state != "error":
                if cached_tags and cached_vectors:
                    self.summary = "Library: folder restored; saved tags and embeddings reused."
                self.scanned_at = time.time()
                self.progress = {"percent":100,"eta":0,"label":"Map ready"}
                self.log_total_time(action, started_at)
                self.state = "idle"
            self.refresh()
        except Exception as e:
            self.state = "error"
            self.error = str(e)
        finally:
            self.proc = None
            self.stage = ""
            self._drift_at = 0.0      # re-check the library on the next poll
            self._coverage_at = 0.0

    # ---- drift: has the library changed since the map was built? ----
    def changed(self):
        """True when the library looks different from the CSV on disk.

        Cheap on purpose (a walk of the audio extensions, cached for
        `DRIFT_TTL`) and advisory: the map says "changes detected" and points
        at Scan, it never starts one by itself.
        """
        if self.state == "scanning":
            return False
        now = time.monotonic()
        if now - self._drift_at > self.DRIFT_TTL:
            self._drift = self._drifted()
            self._drift_at = now
        return self._drift

    def _drifted(self):
        csv_path = self.csv_path
        if not csv_path.exists():
            return False      # no map yet: the dialog already says so
        try:
            built = csv_path.stat().st_mtime_ns
        except OSError:
            return False
        rows = self._mapped_tag_rows()
        roots = [(root, "") for root in [self.music_dir] + self.sources()]
        paths = X.scan_sources(roots=roots)
        mapped = {os.path.normcase(os.path.abspath(path)) for path, _ in rows}
        current = {os.path.normcase(os.path.abspath(path)) for path in paths}
        if len(paths) != len(rows) or mapped != current:
            return True
        for path in paths:
            _, stamp = X.inspect(path)
            if stamp is not None and stamp > built:
                return True
        return False



class Handler(BaseHTTPRequestHandler):
    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            # A browser can close an in-flight request when the map reloads.
            pass

    server_version = "MusicExplorer/1.1"

    @property
    def cfg(self):
        return self.server.cfg

    def log_message(self, *args):
        pass

    def _origin_ok(self):
        """Only file:// pages (Origin: null) may drive the server.

        The port is now predictable so the map can find it without a query
        string; the trade-off is that any website could otherwise POST here.
        Browsers always send Origin on a cross-origin request, and a file page
        sends `null`, so that is the line to draw. Requests without an Origin
        (curl, the test suite, a local tool) are unaffected.
        """
        origin = self.headers.get("Origin")
        return not origin or origin == "null"

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", filename=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        if self._origin_ok():
            # Echo `null` rather than `*`: the map is a file page, and a wildcard
            # would invite every website on the machine to call these endpoints.
            self.send_header("Access-Control-Allow-Origin",
                             self.headers.get("Origin") or "null")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Cache-Control", "no-store")
        if filename:
            self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.send_header("Access-Control-Expose-Headers", "Content-Disposition")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code, payload):
        self._send(code, json.dumps(payload).encode("utf-8"))

    def do_OPTIONS(self):
        self._send(204 if self._origin_ok() else 403)

    def do_GET(self):
        self.cfg.last_hit = time.monotonic()
        if not self._origin_ok():
            self._json(403, {"error": "origin not allowed"}); return
        route = self.path.split("?")[0]
        if route == "/":
            self._send(200, index_page(self.cfg.port), "text/html; charset=utf-8")
        elif self.path == "/api/status?session=1":
            # Launcher probes need an answer even while drift or a scan holds the lock.
            self._json(200, {"app": APP_ID, "state": self.cfg.state, "stage": self.cfg.stage})
        elif route == "/api/status":
            # `changed` walks the library, so it is computed before the lock and
            # cached by Config (DRIFT_TTL) rather than once per poll.
            changed = self.cfg.changed()
            missing_tags, unapplied_tags = self.cfg.mapped_tracks_missing_tags()
            with self.cfg.lock:
                payload = {"app": APP_ID, "state": self.cfg.state,
                           "stage": self.cfg.stage,
                           "progress": self.cfg.progress,
                           "tracks": self._track_count(),
                           "summary": self.cfg.summary, "error": self.cfg.error,
                           "log": list(self.cfg.log[-12:]),
                           "scanned_at": self.cfg.scanned_at,
                           "changed": changed,
                           "missing_essentia": missing_tags,
                           "unapplied_essentia": unapplied_tags,
                           "essentia_available": bool(self.cfg.tagger_cmd),
                           "update_requires_rebuild": self.cfg.state != "scanning" and self.cfg.update_requires_rebuild,
                           "repair_rebuild": self.cfg.repair_rebuild,
                           "map_built_at": self._map_mtime()}
            payload.update(self._sources_payload())
            self._json(200, payload)
        elif route == "/api/sources":
            self._json(200, self._sources_payload())
        elif route == "/api/map-export":
            self._export_map()
        else:
            self._json(404, {"error": "not found"})

    def _saved_maps(self):
        import sqlite3

        if self.headers.get("Origin") != "null":
            self._json(403, {"error": "Open the map as a local file"}); return
        body = self._body()
        if not isinstance(body, dict) or body.get("action") not in ("list", "save", "rename", "delete", "preview"):
            self._json(400, {"error": "Invalid saved map action"}); return
        action = body["action"]
        try:
            with self.cfg.lock:
                if self.cfg.state == "scanning":
                    self._json(409, {"error": "Wait for the current map operation to finish."}); return
                base = Path(X.USER_DATA).absolute()
                folder = base / "exports" / "maps"
                # Never follow a link or junction in the state path, even when it
                # points back into user_data. Do not create directories for a list.
                for part in (base, base / "exports", folder):
                    if part.is_symlink() or (hasattr(part, "is_junction") and part.is_junction()):
                        raise ValueError("Saved map folder cannot be a link.")
                for root in [self.cfg.music_dir] + self.cfg.configured_sources():
                    if X.inside(str(folder.resolve()), str(Path(root).resolve())):
                        raise ValueError("The export folder is inside a music folder.")
                if folder.exists() and not folder.is_dir():
                    raise ValueError("Saved map folder is not a directory.")
                entries = list(folder.iterdir()) if folder.exists() else []
                def checked_name(name):
                    library_groups.map_profile_file(folder, name, max_length=40)
                    return name
                def lookup(name):
                    matches = [p for p in entries if p.name.casefold() == (name + ".json").casefold()]
                    if len(matches) > 1:
                        raise ValueError("Ambiguous saved map name.")
                    if matches and (matches[0].is_symlink() or
                                    (hasattr(matches[0], "is_junction") and matches[0].is_junction()) or
                                    not matches[0].is_file()):
                        raise ValueError("Saved map must be a regular file.")
                    return matches[0] if matches else None
                if action == "list":
                    names = []
                    for entry in entries:
                        if entry.suffix.casefold() != ".json":
                            continue
                        try:
                            checked_name(entry.stem)
                            if lookup(entry.stem) == entry:
                                names.append(entry.stem)
                        except ValueError:
                            continue
                    self._json(200, {"names": sorted(names, key=lambda n: (n.casefold(), n))}); return
                name = checked_name(body.get("name"))
                existing = lookup(name)
                if action == "save":
                    if "replace" in body and type(body["replace"]) is not bool:
                        raise ValueError("Invalid replace flag.")
                    view = body.get("view")
                    if view is not None:
                        view = library_groups.map_settings(view)
                    if existing and not body.get("replace", False):
                        self._json(409, {"error": "A saved map with that name already exists."}); return
                    snapshot = X.saved_map()
                    data = portable_map.make_archive(X, [self.cfg.music_dir] + self.cfg.configured_sources(), snapshot=snapshot, local_fast=True)
                    if view is not None:
                        archive = json.loads(data)
                        archive["view"] = view
                        data = json.dumps(archive, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
                    if len(data) > portable_map.MAX_UPLOAD:
                        raise ValueError("Saved map is too large to import.")
                    folder.mkdir(parents=True, exist_ok=True)
                    destination = existing or folder / (name + ".json")
                    temp = folder / (".saved-map-" + secrets.token_hex(16) + ".tmp")
                    try:
                        with temp.open("xb") as f:
                            f.write(data)
                        os.replace(temp, destination)
                    finally:
                        temp.unlink(missing_ok=True)
                elif not existing:
                    self._json(404, {"error": "Saved map not found."}); return
                elif action == "rename":
                    new_name = checked_name(body.get("newName"))
                    other = lookup(new_name)
                    if other and other != existing:
                        self._json(409, {"error": "A saved map with that name already exists."}); return
                    destination = folder / (new_name + ".json")
                    if existing.name != destination.name:
                        existing.rename(destination)
                elif action == "delete":
                    existing.unlink()
                else:
                    if existing.stat().st_size > portable_map.MAX_UPLOAD:
                        raise ValueError("Saved map is too large.")
                    bundle = portable_map.read_archive(existing.read_bytes(), X)
                    view = bundle.get("view")
                    if view is not None:
                        view = library_groups.map_settings(view)
                    self._map_import_preview(bundle, named_view=view, named=True)
                    return
                self._json(200, {"ok": True})
        except (ValueError, OSError, KeyError, TypeError, IndexError, sqlite3.Error) as exc:
            self._json(400, {"error": str(exc) or "Saved map operation failed."})

    def _sources_payload(self):
        folders = self.cfg.configured_sources()
        roots = [self.cfg.music_dir] + folders
        return {
            "music_dir": self.cfg.music_dir,
            "folders": folders,
            "unavailable_roots": [root for root in roots if not os.path.isdir(root)],
            "scan_roots_available": any(os.path.isdir(root) for root in roots),
        }

    def _track_count(self):
        try:
            with open(X.OUT_CSV, newline="", encoding="utf-8-sig") as f:
                return max(0, sum(1 for _ in csv.DictReader(f)))
        except Exception:
            return 0

    def _map_mtime(self):
        try:
            return X.OUT_HTML.stat().st_mtime
        except OSError:
            return 0.0

    def _body(self, limit=4096):
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if n <= 0 or n > limit:
            return None
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return None

    def do_POST(self):
        self.cfg.last_hit = time.monotonic()
        if not self._origin_ok():
            self._json(403, {"error": "origin not allowed"}); return
        with self.cfg.lock:
            closing = self.cfg.exit.is_set()
            if not closing:
                self.cfg.active_posts += 1
        if closing:
            self._body()
            self._json(503, {"error": "The session is closing."}); return
        try:
            self._dispatch_post()
        finally:
            with self.cfg.lock:
                self.cfg.active_posts -= 1

    def _dispatch_post(self):
        route = self.path.split("?")[0]
        if route in ("/api/map-import-preview", "/api/map-import-folder", "/api/map-import"):
            self._import_map(route)
        elif route == "/api/saved-maps":
            self._saved_maps()
        elif route == "/api/reveal":
            data = self._body()
            if not isinstance(data, dict):
                self._json(400, {"error": "expected a JSON object"}); return
            path, reason = valid_reveal_path(data.get("path"), self.cfg.allowed,
                                             [self.cfg.music_dir] + self.cfg.sources())
            if not path:
                self._json(400, {"error": reason}); return
            try:
                opened = self.cfg.opener(path)
            except Exception as e:
                self._json(500, {"error": f"could not open Explorer: {e}"}); return
            if opened is False:
                # The opener reports False when Explorer would not take it; say
                # so instead of claiming success and leaving a stray window.
                self._json(500, {"error": "Explorer did not accept the request"}); return
            self._json(200, {"ok": True})
        elif route == "/api/copy-files":
            data = self._body(2 * 1024 * 1024)
            if not isinstance(data, dict) or set(data) != {"paths"}:
                self._json(400, {"error": "expected a paths list"}); return
            candidates = data["paths"]
            if not isinstance(candidates, list) or not candidates:
                self._json(400, {"error": "Select at least one track"}); return
            if len(candidates) > 10000:
                self._json(400, {"error": "Select 10,000 tracks or fewer"}); return
            paths, seen = [], set()
            roots = [self.cfg.music_dir] + self.cfg.sources()
            for index, candidate in enumerate(candidates, 1):
                path, reason = valid_reveal_path(candidate, self.cfg.allowed, roots)
                if not path:
                    self._json(400, {"error": f"Track {index} cannot be copied: {reason}"}); return
                key = os.path.normcase(path)
                if key not in seen:
                    seen.add(key)
                    paths.append(path)
            try:
                copied = copy_files_to_clipboard(paths)
            except Exception as e:
                self._json(500, {"error": f"Could not copy tracks to the clipboard: {e}"}); return
            if copied is False:
                self._json(500, {"error": "Windows did not accept the file clipboard"}); return
            self._json(200, {"ok": True, "copied": len(paths)})
        elif route == "/api/track-overrides":
            if self.headers.get("Origin") != "null":
                self._json(403, {"error": "Open the map as a local file"}); return
            body = self._body()
            try:
                with self.cfg.lock:
                    file = self.cfg.override_path
                    values = json.loads(file.read_text(encoding="utf-8")) if file.exists() else {}
                    if body == {"read": True}:
                        self._json(200, {"overrides":values}); return
                    if self.cfg.state == "scanning":
                        self._json(409, {"error":"Wait for the scan to finish"}); return
                    if isinstance(body, dict) and set(body) == {"resetAll"} and body["resetAll"] is True:
                        if values:
                            library_groups.store(file, {})
                        self._json(200, {"ok": True, "cleared": len(values)}); return
                    if not isinstance(body, dict) or set(body) != {"path","field","value"}:
                        raise ValueError("Invalid edit")
                    path, why = valid_reveal_path(body["path"], self.cfg.allowed, [self.cfg.music_dir]+self.cfg.sources())
                    if not path:
                        raise ValueError(why)
                    ids = json.loads((file.parent/"additions.json").read_text(encoding="utf-8"))["ids"]
                    key = ids.get(body["path"])
                    if not key:
                        raise ValueError("Reload the current map before editing")
                    field, value = body["field"], body["value"]
                    edit = values.setdefault(key, {})
                    if field == "restore" and value is None:
                        values.pop(key)
                    elif field == "userVocal" and value in ("vocals","instrumental"):
                        edit[field] = value
                    elif field == "userGroup" and value in [g["id"] for g in X.group_config()]:
                        edit[field] = value
                    else:
                        raise ValueError("Unknown override")
                    library_groups.store(file, values)
                    self._json(200, {"override":values.get(key,{})})
            except (ValueError, OSError, KeyError) as e:
                self._json(400, {"error":str(e)})
        elif route == "/api/preferences":
            if self.headers.get("Origin") != "null":
                self._json(403, {"error": "Open the map as a local file"}); return
            try:
                body = self._body(2 * 1024 * 1024)
                path = X.USER_DATA / "config" / "preferences.json"
                with self.cfg.lock:
                    if isinstance(body, dict) and body.get("read") is True:
                        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
                    else:
                        value = body.get("values") if isinstance(body, dict) else None
                        if not isinstance(value, dict) or len(value) > 30 or any(
                                not isinstance(k, str) or not k.startswith("sogravis") or
                                not isinstance(v, str) or
                                len(v) > (512 * 1024 if k == "sogravisQuickList" else 8192)
                                for k, v in value.items()):
                            raise ValueError("Invalid preferences")
                        library_groups.store(path, value)
                self._json(200, {"ok": True, "values": value})
            except (OSError, ValueError, TypeError) as e:
                self._json(400, {"error": str(e)})
        elif route in ("/api/mood-preview", "/api/profiles"):
            profiles = library_groups
            if self.headers.get("Origin") != "null":
                self._json(403, {"error":"Open the map as a local file"}); return
            body = self._body(512 * 1024)
            try:
                if not isinstance(body,dict):
                    raise ValueError("Expected an object")
                if route == "/api/mood-preview":
                    defs = profiles.validate(body.get("groups"))
                    focus = body.get("focus")
                    if focus is not None and focus not in [g["name"] for g in defs]:
                        raise ValueError("Select a mood in the editor")
                    self._json(200,X.mood_preview(defs,focus)); return
                kind, action, name = body.get("kind"), body.get("action"), body.get("name")
                folder = profiles.profile_dir(X.USER_DATA,kind)
                validate = profiles.validate if kind=="mood" else profiles.map_settings
                with self.cfg.lock:
                    if action=="list":
                        names = sorted(p.stem for p in folder.glob("*.json")
                                       if p.is_file() and p.stem.casefold() != "default")
                        self._json(200, {"names": names}); return
                    if action == "load" and kind == "mood" and name == "Default":
                        path = folder / "Default.json"
                        try:
                            value = validate(json.loads(path.read_text(encoding="utf-8")))
                        except FileNotFoundError:
                            value = X.group_defaults()
                        except (ValueError, OSError) as e:
                            self._json(200, {"ok": True, "value": X.group_defaults(),
                                             "warning": f"Default.json could not be loaded; using built-in moods: {e}"})
                            return
                        self._json(200, {"ok": True, "value": value}); return
                    profile_file = profiles.profile_file if kind == "mood" else profiles.map_profile_file
                    if kind == "map" and action == "save":
                        try:
                            file = profile_file(folder, name)
                        except ValueError:
                            file = profile_file(folder, name, max_length=40)
                        if not (body.get("overwrite") is True and file.is_file()):
                            file = profile_file(folder, name, max_length=40)
                    else:
                        file = profile_file(folder,name)
                    if kind == "map" and file.is_symlink():
                        raise ValueError("Profile not found or unsafe")
                    if action=="load":
                        value = validate(json.loads(file.read_text(encoding="utf-8")))
                    elif action=="save":
                        if file.exists() and body.get("overwrite") is not True:
                            self._json(409,{"error":"A profile already has that name"}); return
                        if body.get("overwrite") is True and not file.is_file():
                            self._json(409,{"error":"Profile no longer exists; use Save As to create it"}); return
                        value = validate(body.get("value"))
                        if kind == "map" and file.with_suffix(".tmp").is_symlink():
                            raise ValueError("Profile not found or unsafe")
                        profiles.store(file,value)
                    elif action=="rename":
                        target = (profile_file(folder, body.get("new_name"), max_length=40)
                                  if kind == "map" else profile_file(folder, body.get("new_name")))
                        if file.is_symlink() or not file.is_file():
                            raise ValueError("Profile not found or unsafe")
                        if target.exists() or target.is_symlink():
                            self._json(409,{"error":"A profile already has that name"}); return
                        file.rename(target)
                        value = None
                    elif action=="delete":
                        if file.is_symlink() or not file.is_file():
                            raise ValueError("Profile not found or unsafe")
                        file.unlink()
                        value = None
                    else:
                        raise ValueError("Unknown profile action")
                self._json(200,{"ok":True,"value":value})
            except (ValueError, OSError, KeyError, IndexError, TypeError) as e:
                self._json(400,{"error":str(e)})
        elif route == "/api/groups":
            if self.headers.get("Origin") != "null":
                self._json(403, {"error": "Open the map as a file to save groups"}); return
            try:
                groups = library_groups.validate(self._body(512 * 1024))
                ok = self.cfg.start_scan(groups)
                self._json(202 if ok else 409, {"ok": ok, "error": "" if ok else self.cfg.error or "Scan in progress"})
            except ValueError as e:
                self._json(400, {"error": str(e)})
            except OSError as e:
                self._json(500, {"error": str(e)})
        elif route in ("/api/rebuild", "/api/full-rebuild"):
            if self.headers.get("Origin") != "null":
                self._json(403, {"error": "Open the map as a local file"}); return
            try:
                groups = library_groups.validate(self._body(512 * 1024))
                ok = (self.cfg.start_scan(groups, full_rebuild=True, force_analysis=True)
                      if route == "/api/full-rebuild" else self.cfg.start_scan(groups, full_rebuild=True))
                self._json(202 if ok else 409, {
                    "ok": ok, "error": "" if ok else self.cfg.error or "Scan in progress"})
            except ValueError as e:
                self._json(400, {"error": str(e)})
            except OSError as e:
                self._json(500, {"error": str(e)})
        elif route == "/api/scan":
            ok = self.cfg.start_scan()
            self._json(202 if ok else 409,
                       {"ok": ok, "scanning": self.cfg.state == "scanning",
                        "unchanged": self.cfg.scan_unchanged,
                        "error": "" if ok else self.cfg.error or "Scan could not start"})
        elif route == "/api/stop":
            self._json(200, {"ok": self.cfg.stop_scan()})
        elif route == "/api/set-library":
            self._set_library()
        elif route == "/api/add-source":
            self._add_source()
        elif route == "/api/edit-source":
            self._edit_source()
        elif route == "/api/remove-source":
            self._remove_source()
        elif route == "/api/open-map":
            self.cfg.opener_target("map")
            self._json(200, {"ok": True})
        elif route == "/api/open-output":
            self.cfg.opener_target("output")
            self._json(200, {"ok": True})
        elif route == "/api/desktop-shortcut":
            if self.headers.get("Origin") != "null":
                self._json(403, {"error": "Open the map as a local file"}); return
            try:
                create_desktop_shortcut([self.cfg.music_dir] + self.cfg.configured_sources())
            except (OSError, ValueError, subprocess.SubprocessError) as e:
                self._json(400, {"error": str(e)}); return
            self._json(200, {"ok": True})
        elif route == "/api/exit":
            self._body()  # Read the request before closing its Windows socket.
            with self.cfg.lock:
                # A scan can be finishing its refresh after setting state to idle.
                # Other in-flight requests include folder pickers and state writes.
                busy = self.cfg.state == "scanning" or self.cfg.stage or self.cfg.active_posts > 1
                if not busy:
                    self.cfg.exit.set()
            if busy:
                self._json(409, {"error": "The session is finishing an operation."})
            else:
                self._json(200, {"ok": True})
        else:
            self._json(404, {"error": "not found"})

    def _export_map(self):
        transfer = portable_map
        import sqlite3

        if self.headers.get("Origin") != "null":
            self._json(403, {"error": "Open the map as a local file"}); return
        try:
            with self.cfg.lock:
                if self.cfg.state == "scanning":
                    self._json(409, {"error": "Wait for the current map operation to finish."}); return
                snapshot = X.saved_map()
                data = transfer.make_archive(
                    X, [self.cfg.music_dir] + self.cfg.configured_sources(), snapshot=snapshot)
                track_count = len(snapshot["tracks"])
                export_dir = X.USER_DATA / "exports"
                for root in [self.cfg.music_dir] + self.cfg.configured_sources():
                    try:
                        export_dir.resolve().relative_to(Path(root).resolve())
                    except ValueError:
                        continue
                    raise ValueError("The export folder is inside a music folder.")
                export_dir.mkdir(parents=True, exist_ok=True)
                filename = transfer.filename(track_count)
                destination = export_dir / filename
                if destination.exists():
                    destination = export_dir / (destination.stem + "_" + secrets.token_hex(4) + destination.suffix)
                temporary = destination.with_suffix(destination.suffix + ".tmp")
                temporary.write_bytes(data)
                os.replace(temporary, destination)
        except (ValueError, OSError, KeyError, TypeError, IndexError, sqlite3.Error) as exc:
            self._json(400, {"error": str(exc)}); return
        self._send(200, data, "application/json; charset=utf-8",
                   filename=transfer.filename(track_count))

    def _map_import_preview(self, bundle, named_view=None, named=False):
        # Caller holds cfg.lock for saved maps; ordinary upload acquires it here.
        available = {os.path.normcase(str(Path(root).resolve())): root
                     for root in [self.cfg.music_dir] + self.cfg.sources() if os.path.isdir(root)}
        selections = [available.get(os.path.normcase(os.path.normpath(root))) or _local_import_folder(root)
                      for root in bundle["roots"]]
        token = secrets.token_urlsafe(24)
        self.cfg.map_transfer = token, bundle, selections, named
        response = {"ok": True, "token": token, "roots": bundle["roots"],
                    "selections": selections, "tracks": len(bundle["tracks"])}
        if named:
            response["view"] = named_view
        self._json(200, response)

    def _import_map(self, route):
        transfer = portable_map

        if self.headers.get("Origin") != "null":
            self._json(403, {"error": "Open the map as a local file"}); return
        if route.endswith("-preview"):
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= transfer.MAX_UPLOAD:
                    raise ValueError("Choose a Sogravis Map JSON file under 64 MB.")
                bundle = transfer.read_archive(self.rfile.read(length), X)
            except (ValueError, OSError, TypeError) as exc:
                self._json(400, {"error": str(exc)}); return
            with self.cfg.lock:
                if self.cfg.state == "scanning":
                    self._json(409, {"error": "Wait for the current map operation to finish."}); return
                self._map_import_preview(bundle)
            return
        data = self._body()
        with self.cfg.lock:
            pending = self.cfg.map_transfer
            if not pending or not isinstance(data, dict) or pending[0] != data.get("token"):
                self._json(400, {"error": "Select the map archive again."}); return
            if self.cfg.state == "scanning":
                self._json(409, {"error": "Wait for the current map operation to finish."}); return
            if route == "/api/map-import":
                try:
                    roots = []
                    for choice in pending[2]:
                        if not choice or not os.path.isdir(choice):
                            continue
                        real = str(Path(choice).resolve(strict=True))
                        if any(c in real for c in ";\r\n") or " #" in real:
                            raise ValueError("A selected folder cannot be stored in the library configuration.")
                        if not any(X.inside(real, root) for root in roots):
                            roots = [root for root in roots if not X.inside(root, real)]
                            roots.append(real)
                    if not roots:
                        raise ValueError("Choose at least one destination music folder.")
                    previous = [self.cfg.music_dir] + self.cfg.configured_sources()
                    for target in (X.DATA_DIR, X.CACHE_DIR, X.OUT_CSV.parent, self.cfg.env_path):
                        if any(X.inside(str(target.resolve()), r) for r in roots + previous):
                            raise ValueError("The app's data or configuration is inside a music folder.")
                except (ValueError, OSError) as exc:
                    self._json(400, {"error": str(exc)}); return
                self.cfg.state = "scanning"
                self.cfg.stage = "import"
                self.cfg.progress = {"label": "Checking saved map tracks" if pending[3] else "Matching imported tracks by file content"}
                self.cfg.error = self.cfg.summary = ""
        if route.endswith("-folder"):
            index = data.get("index")
            if type(index) is not int or not 0 <= index < len(pending[2]):
                self._json(400, {"error": "Invalid archive folder"}); return
            try:
                choice = self.cfg.picker(pending[2][index] or self.cfg.music_dir, "Find the imported music tracks")
                if not choice:
                    self._json(200, {"cancelled": True}); return
                folder = str(Path(choice).resolve(strict=True))
                if not os.path.isdir(folder):
                    raise ValueError("Choose an available music folder.")
                with self.cfg.lock:
                    if self.cfg.map_transfer is not pending or self.cfg.state == "scanning":
                        self._json(409, {"error": "The map import selection changed."}); return
                    pending[2][index] = folder
            except (ValueError, OSError) as exc:
                self._json(400, {"error": str(exc)}); return
            self._json(200, {"ok": True, "folder": folder})
            return
        try:
            result = transfer.install(X, pending[1], roots, self.cfg.env_path,
                                      f"http://127.0.0.1:{self.cfg.port}", local_fast=pending[3])
        except Exception as exc:
            with self.cfg.lock:
                self.cfg.state = "error"
                self.cfg.stage = ""
                self.cfg.error = str(exc)
            self._json(400, {"error": str(exc)}); return
        with self.cfg.lock:
            self.cfg.music_dir = roots[0]
            self.cfg.refresh()
            self.cfg.map_transfer = None
            self.cfg.scanned_at = time.time()
            self.cfg._drift_at = 0.0
            self.cfg._coverage_at = 0.0
            self.cfg.repair_rebuild = False
            self.cfg.summary = f"Imported {result['matched']} tracks; {result['unmatched']} unmatched"
            self.cfg.stage = ""
            self.cfg.state = "idle"
            self.cfg.progress = {"percent": 100, "label": "Map imported"}
        self._json(200, {"ok": True, **result})

    # ---- source management ----
    def _add_source(self):
        folder = self.cfg.picker(self.cfg.music_dir, "Add a folder to the map")
        if not folder:
            self._json(200, {"ok": False, "cancelled": True}); return
        try:
            real = str(Path(folder).expanduser().resolve(strict=True))
        except (OSError, ValueError) as e:
            self._json(400, {"error": f"unusable folder: {e}"}); return
        if not os.path.isdir(real):
            self._json(400, {"error": "not a folder"}); return
        if X.inside(real, self.cfg.music_dir):
            self._json(400, {"error": "already inside the library"}); return
        if X.inside(self.cfg.music_dir, real):
            self._json(400, {"error": "that folder contains the library"}); return
        folders = self.cfg.configured_sources()
        if os.path.normcase(real) in {os.path.normcase(f) for f in folders}:
            started = self.cfg.start_scan()
            self._json(200, {"ok": True, "folder": real,
                             "scanning": started and not self.cfg.scan_unchanged,
                             "unchanged": self.cfg.scan_unchanged,
                             "error": "" if started else self.cfg.error})
            return
        if any(X.inside(real, f) or X.inside(f, real) for f in folders):
            self._json(400, {"error": "that folder overlaps a folder already in the map"})
            return
        with self.cfg.lock:
            if self.cfg.state == "scanning":
                self._json(409, {"error": "Scan in progress; wait for it to finish."}); return
            folders.append(real)
            self.cfg.save_configured_sources(folders)
            started = self.cfg.start_scan()
        self._json(200, {"ok": True, "folder": real,
                         "scanning": started and not self.cfg.scan_unchanged,
                         "unchanged": self.cfg.scan_unchanged,
                         "error": "" if started else self.cfg.error})

    def _edit_source(self):
        data = self._body()
        if not isinstance(data, dict) or not isinstance(data.get("path"), str):
            self._json(400, {"error": "expected {path: ...}"}); return
        old = data["path"]
        folders = self.cfg.configured_sources()
        old_key = os.path.normcase(os.path.abspath(old))
        match = next((path for path in folders
                      if os.path.normcase(os.path.abspath(path)) == old_key), None)
        if match is None:
            self._json(404, {"error": "extra folder is no longer configured"}); return
        old_path = Path(match)
        initial = str(old_path if old_path.is_dir() else
                      old_path.parent if old_path.parent.is_dir() else Path(self.cfg.music_dir))
        folder = self.cfg.picker(initial, "Change an extra music folder")
        if not folder:
            self._json(200, {"ok": False, "cancelled": True}); return
        try:
            real = str(Path(folder).expanduser().resolve(strict=True))
        except (OSError, ValueError) as e:
            self._json(400, {"error": f"unusable folder: {e}"}); return
        if not os.path.isdir(real):
            self._json(400, {"error": "not a folder"}); return
        if os.path.normcase(real) == old_key:
            self._json(200, {"ok": True, "folder": real, "unchanged": True}); return
        if X.inside(real, self.cfg.music_dir) or X.inside(self.cfg.music_dir, real):
            self._json(400, {"error": "that folder overlaps the main library"}); return
        others = [path for path in folders
                  if os.path.normcase(os.path.abspath(path)) != old_key]
        if any(X.inside(real, path) or X.inside(path, real) for path in others):
            self._json(400, {"error": "that folder overlaps another extra folder"}); return
        updated = [real if os.path.normcase(os.path.abspath(path)) == old_key else path
                   for path in folders]
        with self.cfg.lock:
            if self.cfg.state == "scanning":
                self._json(409, {"error": "Scan in progress; wait for it to finish."}); return
            try:
                self.cfg.save_configured_sources(updated)
            except Exception as e:
                self._json(500, {"error": f"could not update the folder list: {e}"}); return
            started = self.cfg.start_scan()
        self._json(200, {"ok": True, "folder": real,
                         "scanning": started and not self.cfg.scan_unchanged,
                         "unchanged": self.cfg.scan_unchanged,
                         "error": "" if started else self.cfg.error})

    def _set_library(self):
        """Point MUSIC_DIR at a folder the user picks, then rescan.

        This is the one place the server writes configuration (`.env`), and it
        touches nothing inside the old or new library. Extra folders that would
        end up inside the new library (or around it) are refused, because they
        would silently stop being extras.
        """
        folder = self.cfg.picker(self.cfg.music_dir, "Choose the music library")
        if not folder:
            self._json(200, {"ok": False, "cancelled": True}); return
        try:
            real = str(Path(folder).expanduser().resolve(strict=True))
        except (OSError, ValueError) as e:
            self._json(400, {"error": f"unusable folder: {e}"}); return
        if not os.path.isdir(real):
            self._json(400, {"error": "not a folder"}); return
        if os.path.normcase(real) == os.path.normcase(self.cfg.music_dir):
            self._json(200, {"ok": True, "folder": real, "unchanged": True}); return
        for extra in self.cfg.configured_sources():
            if X.inside(extra, real) or X.inside(real, extra):
                self._json(400, {"error": f"that folder overlaps an extra folder ({extra}); "
                                          "remove it first"}); return
        with self.cfg.lock:
            if self.cfg.state == "scanning":
                self._json(409, {"error": "Scan in progress; wait for it to finish."}); return
            try:
                X.write_env_music_dir(real, env_path=self.cfg.env_path)
            except Exception as e:
                self._json(500, {"error": f"could not write .env: {e}"}); return
            self.cfg.music_dir = real
            started = self.cfg.start_scan()
        self._json(200, {"ok": True, "folder": real,
                         "scanning": started and not self.cfg.scan_unchanged,
                         "unchanged": self.cfg.scan_unchanged,
                         "error": "" if started else self.cfg.error,
                         "note": "Essentia labels are keyed to the old library; "
                                 "run the tagger for the new one"})

    def _remove_source(self):
        data = self._body()
        if not isinstance(data, dict) or not isinstance(data.get("path"), str):
            self._json(400, {"error": "expected {path: ...}"}); return
        target = os.path.normcase(os.path.abspath(data["path"]))
        kept = [f for f in self.cfg.configured_sources()
                if os.path.normcase(os.path.abspath(f)) != target]
        with self.cfg.lock:
            if self.cfg.state == "scanning":
                self._json(409, {"error": "Scan in progress; wait for it to finish."}); return
            self.cfg.save_configured_sources(kept)
            started = self.cfg.start_scan()
        self._json(200, {"ok": True, "scanning": started and not self.cfg.scan_unchanged,
                         "unchanged": self.cfg.scan_unchanged,
                         "error": "" if started else self.cfg.error})


def create_desktop_shortcut(roots):
    """Create only the app's own shortcut, never overwrite an existing one."""
    if os.name != "nt":
        raise ValueError("Desktop shortcuts are available on Windows only.")
    base = ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    result = subprocess.run(
        base + ["[Environment]::GetFolderPath('DesktopDirectory')"],
        capture_output=True, text=True, check=True, timeout=15)
    if not result.stdout.strip():
        raise ValueError("Windows did not report a Desktop folder.")
    desktop = Path(result.stdout.strip()).resolve(strict=True)
    if any(X.inside(str(desktop), root) for root in roots):
        raise ValueError("The Desktop is inside a configured music folder.")
    shortcut = desktop / "Sogravis Map.lnk"
    batch = "Start-Sogravis.bat" if os.environ.get("SOGRAVIS_ONLINE_FULL") == "1" else "start.bat"
    launcher = Path(sys.executable) if getattr(sys, "frozen", False) else BASE_DIR / batch
    icon = BASE_DIR / "app" / "frontend" / "templates" / "icons" / "Sogravis Map Icon.ico"
    if not launcher.is_file() or not icon.is_file():
        raise ValueError("The launcher or shortcut icon is missing.")
    env = dict(os.environ, SOGRAVIS_LINK=str(shortcut), SOGRAVIS_LAUNCHER=str(launcher),
               SOGRAVIS_ICON=str(icon), SOGRAVIS_HOME=str(BASE_DIR))
    script = (
        "$ErrorActionPreference='Stop'\n"
        "$w=New-Object -ComObject WScript.Shell\n"
        "if (Test-Path -LiteralPath $env:SOGRAVIS_LINK) {\n"
        "  $s=$w.CreateShortcut($env:SOGRAVIS_LINK)\n"
        "  if ($s.TargetPath -ne $env:SOGRAVIS_LAUNCHER -or $s.Arguments) { exit 2 }\n"
        "} else {\n"
        "  $s=$w.CreateShortcut($env:SOGRAVIS_LINK)\n"
        "  $s.TargetPath=$env:SOGRAVIS_LAUNCHER\n"
        "  $s.WorkingDirectory=$env:SOGRAVIS_HOME\n"
        "  $s.IconLocation=$env:SOGRAVIS_ICON+',0'\n"
        "  $s.Save()\n"
        "}\n"
    )
    result = subprocess.run(base + [script], env=env, capture_output=True, timeout=15)
    if result.returncode == 2:
        raise ValueError("A different Sogravis Map shortcut already exists on your Desktop.")
    if result.returncode:
        raise ValueError("Windows could not create the Desktop shortcut.")


def _open_target(port, what):
    url = X.OUT_HTML.as_uri() if what == "map" else X.OUT_CSV.parent.as_uri()
    try:
        os.startfile(url)
        if what == "output":
            _bring_to_front(str(X.OUT_CSV.parent))
    except Exception:
        import webbrowser
        webbrowser.open(url)


def _port_candidates(first=None, count=10):
    """Ports the server will try, in order. The map probes the same range."""
    start = int(os.getenv("EXPLORER_PORT", "8765")) if first is None else int(first)
    return list(range(start, start + count))


class _Exclusive(ThreadingHTTPServer):
    """A server that really owns its port.

    On Windows SO_REUSEADDR lets a second process bind an address that is
    already in use, which would make the "first free port" search meaningless
    and let two instances share 8765. Exclusive binding is the whole point here.
    """
    allow_reuse_address = os.name != "nt"


def build_server(port=0, idle_seconds=300):
    """Create the server; `port=0` asks the OS for any free port."""
    srv = _Exclusive(("127.0.0.1", port), Handler)
    cfg = Config(srv.server_address[1], idle_seconds=idle_seconds)
    cfg.opener_target = lambda what: _open_target(cfg.port, what)
    srv.cfg = cfg
    return srv, cfg


def bind_server(first=None, idle_seconds=300):
    """Bind a predictable port so a map opened later can still find us.

    A random port only works for the tab start.bat opened, because that URL
    carries the number. A stable range means *any* map on disk, and any tab from
    an earlier run, can locate the live server by probing 8765-8774. If the whole
    range is taken, fall back to a random port: that tab still works via `?api=`.
    """
    for port in _port_candidates(first):
        try:
            return build_server(port, idle_seconds), ""
        except OSError:
            continue
    return build_server(0, idle_seconds), "default port range busy"


def _idle_watch(cfg):
    while not cfg.exit.wait(15):
        if cfg.idle_seconds and time.monotonic() - cfg.last_hit > cfg.idle_seconds:
            cfg.exit.set()
    cfg.exit.set()


def _print_support_notice():
    """Use console colors only for a terminal, preserving Windows attributes."""
    lines = ("Enjoying Sogravis Map? Consider supporting — thank you!",)
    if not sys.stdout.isatty():
        print(*lines, sep="\n", flush=True)
        return
    if os.name != "nt":
        print("\033[33m" + "\n".join(lines) + "\033[0m", flush=True)
        return
    try:
        import ctypes
        import msvcrt
        from ctypes import wintypes

        class ConsoleInfo(ctypes.Structure):
            _fields_ = [("size", wintypes._COORD), ("cursor", wintypes._COORD),
                        ("attributes", wintypes.WORD), ("window", wintypes.SMALL_RECT),
                        ("maximum_size", wintypes._COORD)]

        kernel = ctypes.windll.kernel32
        handle = msvcrt.get_osfhandle(sys.stdout.fileno())
        kernel.GetConsoleScreenBufferInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(ConsoleInfo)]
        kernel.SetConsoleTextAttribute.argtypes = [wintypes.HANDLE, wintypes.WORD]
        info = ConsoleInfo()
        sys.stdout.flush()
        if not kernel.GetConsoleScreenBufferInfo(handle, ctypes.byref(info)):
            raise OSError("Console attributes unavailable")
        if not kernel.SetConsoleTextAttribute(handle, (info.attributes & 0xFFF0) | 0x0E):
            raise OSError("Console color unavailable")
    except (AttributeError, OSError, ValueError):
        print(*lines, sep="\n", flush=True)
        return
    try:
        print(*lines, sep="\n", flush=True)
    finally:
        kernel.SetConsoleTextAttribute(handle, info.attributes)


def run(port=None, idle_seconds=300, autoscan=False, on_ready=None):
    """Serve until Exit or the idle timeout.

    Scanning is a user action: `autoscan` is off, so start.bat opens the last map
    and the settings dialog runs a scan only when asked. The server takes the
    first free port in the default range so a map opened later can find it;
    `port` overrides that, and `port=0` asks the OS. `on_ready(api_url)` fires
    immediately so the launcher can open the map with the port attached.
    """
    if port is None:
        (srv, cfg), trouble = bind_server(idle_seconds=idle_seconds)
        if trouble:
            print(f"{trouble}: using a random port, so only this tab can reach it.")
    else:
        srv, cfg = build_server(port, idle_seconds)
    threading.Thread(target=_idle_watch, args=(cfg,), daemon=True).start()
    api_url = f"http://127.0.0.1:{cfg.port}"
    if autoscan:
        cfg.start_scan()
    print(f"Server on {api_url}/ (map: {X.OUT_HTML})", flush=True)
    _print_support_notice()
    if on_ready:
        try:
            on_ready(api_url)
        except Exception as e:
            print("Could not open the map:", e)
    try:
        srv.timeout = 0.5
        while not cfg.exit.is_set():
            srv.handle_request()
    finally:
        srv.server_close()
    print("Server stopped.")


if __name__ == "__main__":
    X.require_music_dir()
    run(autoscan="--scan" in sys.argv,
        idle_seconds=int(os.getenv("EXPLORER_IDLE_SECONDS", "300")))
