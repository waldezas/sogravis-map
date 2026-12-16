"""Start the local server and open the map in the default browser.

Called by start.bat. Two rules shape this file:

- no scan on startup: an existing map keeps its embedded data, and the settings
  dialog (⚙) scans only when you ask for one;
- no private app window: the map opens as a normal tab in whatever browser you
  have set as default. The server address travels in the page URL
  (`?api=http://127.0.0.1:<port>`), so the map needs no rewrite to gain settings.

First launch opens an empty map shell; the user chooses a library before scanning.
"""
import concurrent.futures
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from contextlib import ExitStack, contextmanager
from pathlib import Path

from app.core.paths import PROJECT_ROOT
from app.core.user_paths import prepare_user_data

BASE_DIR = PROJECT_ROOT


def map_url(map_path, api=""):
    """file:// URL of the map, with the server address as a query parameter."""
    # A file URI needs an absolute path; resolve so a relative argument (a probe,
    # or a call made before cwd changes) cannot raise here.
    base = Path(map_path).resolve().as_uri()
    if not api:
        return base
    return f"{base}?api={urllib.parse.quote(str(api), safe='')}"


def show_map(map_path, api=""):
    """Open the map in the user's default browser; print it if that fails."""
    url = map_url(map_path, api)
    if not webbrowser.open(url):
        print("Could not open a browser. Open this yourself:")
        print(url)


def run_frozen_helper(mode):
    """Entry points used by frozen subprocesses for scans and folder picking."""
    if mode == "--sogravis-scan":
        from app.core import explorer
        os.environ["HF_HOME"] = str(explorer.USER_DATA / "cache" / "huggingface")
        prepare_user_data(BASE_DIR)
        explorer.load_settings()
        args = sys.argv[2:]
        if args not in ([], ["--rebuild-layout"], ["--rebuild-all"]):
            raise SystemExit("Unknown scan arguments: " + " ".join(args))
        explorer.main(full_rebuild=bool(args), force_analysis=args == ["--rebuild-all"])
        return True
    if mode == "--sogravis-pick-folder":
        import tkinter as tk
        from tkinter import filedialog
        title = sys.argv[2] if len(sys.argv) > 2 else "Choose a folder"
        initial = sys.argv[3] if len(sys.argv) > 3 else None
        root = tk.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        selected = filedialog.askdirectory(title=title, initialdir=initial)
        root.destroy()
        sys.stdout.buffer.write(((selected or "") + "\n").encode("utf-8"))
        return True
    if mode == "--sogravis-offline-smoke":
        # A generated tone, never a library input. No user state is written.
        import math
        import struct
        import tempfile
        import wave
        import numpy as np
        from app.core import explorer as X
        exe = X.ffmpeg_executable()
        if not exe:
            raise SystemExit("Bundled FFmpeg is missing")
        with tempfile.TemporaryDirectory(prefix="sogravis-smoke-") as temp:
            wav = Path(temp) / "generated.wav"
            m4a = wav.with_suffix(".m4a")
            with wave.open(str(wav), "wb") as stream:
                stream.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                stream.writeframes(b"".join(
                    struct.pack("<h", round(3000 * math.sin(2 * math.pi * 440 * i / 48000)))
                    for i in range(48000)))
            subprocess.run([exe, "-v", "error", "-nostdin", "-i", str(wav), "-c:a", "aac", str(m4a)],
                           check=True, timeout=60)
            decoded = X._decode_to_wav(m4a)
            if not decoded:
                raise SystemExit("Bundled FFmpeg could not decode the smoke fixture")
            try:
                paths, audio, text, _ = X._compute_embeddings(
                    [decoded], ["a musical tone"], {}, write_cache=False)
                if len(paths) != 1 or audio.shape != (1, 512) or text.shape != (1, 512) \
                        or not np.isfinite(audio).all() or not np.isfinite(text).all():
                    raise SystemExit("Bundled CLAP failed the synthetic audio/text smoke test")
            finally:
                Path(decoded).unlink(missing_ok=True)
        return True
    return False


@contextmanager
def startup_mutex():
    """Serialize Windows launches until the replacement helper is listening."""
    if os.name != "nt":
        yield
        return

    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.ReleaseMutex.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.CreateMutexW(None, False, r"Local\SogravisMapLauncher")
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # A finite wait lets Python handle Ctrl+C while another launch is waiting.
        result = kernel.WaitForSingleObject(handle, 500)
        while result == 0x0102:  # WAIT_TIMEOUT
            result = kernel.WaitForSingleObject(handle, 500)
        # An abandoned mutex is acquired too, so a failed launch is recoverable.
        if result not in (0x0000, 0x0080):
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def _session_status(port, app_id):
    try:
        with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/status?session=1", timeout=1) as response:
            status = json.loads(response.read().decode("utf-8"))
    except (OSError, ValueError):
        return None
    return status if isinstance(status, dict) and status.get("app") == app_id else None


def find_active_session(ports, app_id="music-explorer"):
    """Return a running Music Explorer server port, if one responds."""
    ports = list(ports)
    if not ports:
        return None
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(ports)) as pool:
        checks = {pool.submit(_session_status, port, app_id): port for port in ports}
        for future in concurrent.futures.as_completed(checks):
            if future.result() is not None:
                return checks[future]
    return None


def _read_session_port(path):
    try:
        with path.open(encoding="ascii") as marker:
            port = int(marker.read(16))
        return port if 1 <= port <= 65535 else None
    except (OSError, ValueError):
        return None


def _record_session_port(path, port):
    # A previous port is only a discovery hint. The app marker is checked before use.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="ascii", dir=path.parent,
                                         prefix=".session-port-", delete=False) as marker:
            temporary = Path(marker.name)
            marker.write(f"{port}\n")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _wait_for_session_close(port, timeout=10):
    deadline = time.monotonic() + timeout
    while True:
        try:
            with socket.socket() as listener:
                # Match the server's binding rules to check that it released the port.
                if os.name != "nt":
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                listener.bind(("127.0.0.1", port))
            return
        except OSError:
            pass
        if time.monotonic() >= deadline:
            raise RuntimeError(f"The previous Sogravis Map session on port {port} did not close.")
        time.sleep(0.1)


def close_active_session(port, app_id):
    """Let the previous session finish its work before requesting shutdown."""
    request = urllib.request.Request(f"http://127.0.0.1:{port}/api/exit",
                                     data=b"{}", headers={"Content-Type": "application/json"})
    waiting = False
    while True:
        status = _session_status(port, app_id)
        if status is None:
            break
        if status.get("state") != "scanning" and not status.get("stage"):
            try:
                with urllib.request.urlopen(request, timeout=2) as response:
                    result = json.loads(response.read().decode("utf-8"))
                if not isinstance(result, dict) or result.get("ok") is not True:
                    raise ValueError("the helper did not confirm shutdown")
                break
            except urllib.error.HTTPError as error:
                error.close()
                if error.code == 503:  # Another request already started shutdown.
                    break
                if error.code != 409:
                    raise RuntimeError("The previous Sogravis Map session refused to close.") from error
            except OSError:
                # The old process may have exited between the status and shutdown requests.
                break
        if not waiting:
            print("Waiting for the previous Sogravis Map session to finish its work...", flush=True)
            waiting = True
        time.sleep(0.5)
    _wait_for_session_close(port)


def main():
    if getattr(sys, "frozen", False) and len(sys.argv) > 1:
        if run_frozen_helper(sys.argv[1]):
            return
    from app.backend import server
    from app.core import explorer as X

    if getattr(sys, "frozen", False):
        os.environ["HF_HOME"] = str(X.USER_DATA / "cache" / "huggingface")

    with ExitStack() as startup:
        startup.enter_context(startup_mutex())
        port_hint = X.USER_DATA / "config" / "session-port"
        previous_port = _read_session_port(port_hint)
        ports = server._port_candidates() + list(range(8765, 8775))
        if previous_port is not None:
            ports.insert(0, previous_port)
        ports = list(dict.fromkeys(ports))
        active_port = find_active_session(ports, server.APP_ID)
        if active_port is not None:
            close_active_session(active_port, server.APP_ID)
        prepare_user_data(BASE_DIR)
        X.load_settings()
        idle = int(os.getenv("EXPLORER_IDLE_SECONDS", "300"))
        if X.OUT_HTML.is_file():
            try:
                X.refresh_map_shell()
            except (OSError, ValueError, SystemExit) as e:
                print("Could not refresh the map template; opening the existing map:", e)
        else:
            X.OUT_DIR.mkdir(parents=True, exist_ok=True)
            defs = X.group_config()
            X.write_html([g["name"] for g in defs], [], defs, api="")

        def on_ready(api):
            try:
                _record_session_port(port_hint, urllib.parse.urlsplit(api).port)
            except OSError as error:
                print("Could not remember the Sogravis Map session port:", error, flush=True)
            startup.close()

            def open_browser():
                try:
                    show_map(X.OUT_HTML, api)
                except Exception as error:
                    print("Could not open the map:", error, flush=True)

            # Start serving status requests before a slow browser open can block a relaunch.
            threading.Thread(target=open_browser, daemon=True).start()

        server.run(autoscan=False, idle_seconds=idle, on_ready=on_ready)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    except SystemExit:
        raise
    except ModuleNotFoundError as e:
        print("Could not start Music Explorer:", e)
        print("Install the runtime dependencies as described in runtime/README.md.")
        sys.exit(1)
    except Exception as e:
        print("Could not start Music Explorer:", e)
        sys.exit(1)
