"""Focused packaged-runtime contracts; no WSL, network or music access."""
import json
import os
import sys
import tempfile
import threading
import urllib.error
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from app.backend import launcher, server
from app.core import explorer, user_paths


class OfflineRuntimeTests(unittest.TestCase):
    def test_relaunch_waits_for_active_work_and_accepted_shutdown(self):
        busy = {"app": server.APP_ID, "state": "scanning", "stage": "tagger"}
        idle = {"app": server.APP_ID, "state": "idle"}
        conflict = urllib.error.HTTPError("", 409, "Operation in progress", None, None)
        with patch.object(launcher, "_session_status", side_effect=[busy, idle, idle]), \
             patch.object(launcher.urllib.request, "urlopen") as request, \
             patch.object(launcher, "_wait_for_session_close") as wait_closed, \
             patch.object(launcher.time, "sleep") as sleep, patch("builtins.print") as notice:
            response = unittest.mock.MagicMock()
            response.__enter__.return_value.read.return_value = b'{"ok": true}'
            request.side_effect = [conflict, response]
            launcher.close_active_session(30917, server.APP_ID)

        self.assertEqual(request.call_count, 2)
        self.assertEqual(request.call_args.args[0].get_method(), "POST")
        self.assertEqual(request.call_args.args[0].full_url, "http://127.0.0.1:30917/api/exit")
        self.assertEqual(sleep.call_count, 2)
        notice.assert_called_once()
        wait_closed.assert_called_once_with(30917)

    def test_relaunch_discovers_random_port_and_unlocks_before_opening_browser(self):
        events = []
        opened = threading.Event()

        @contextmanager
        def lock():
            events.append("lock")
            yield
            events.append("unlock")

        def process_exit(port, app):
            events.append(("close", port))
            self.assertEqual(app, server.APP_ID)

        def run(*, on_ready, **kwargs):
            self.assertFalse(kwargs["autoscan"])
            events.append("bind")
            on_ready("http://127.0.0.1:30918")

        def show(path, api):
            events.append(("open", path, api))
            opened.set()

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            page = root / "explorer.html"
            page.touch()
            marker = root / "config" / "session-port"
            marker.parent.mkdir()
            marker.write_text("30917\n", encoding="ascii")
            with patch.multiple(explorer, USER_DATA=root, OUT_HTML=page,
                                load_settings=unittest.mock.DEFAULT,
                                refresh_map_shell=unittest.mock.DEFAULT), \
                 patch.object(launcher, "prepare_user_data"), \
                 patch.object(launcher, "startup_mutex", lock), \
                 patch.object(launcher, "find_active_session", return_value=30917) as discover, \
                 patch.object(launcher, "close_active_session", process_exit), \
                 patch.object(launcher, "show_map", show), patch.object(server, "run", run):
                launcher.main()
                self.assertTrue(opened.wait(timeout=2))
                self.assertEqual(discover.call_args.args[0][0], 30917)
                self.assertEqual(marker.read_text(encoding="ascii"), "30918\n")

        self.assertEqual(events, ["lock", ("close", 30917), "bind", "unlock",
                                  ("open", page, "http://127.0.0.1:30918")])

    def test_first_launch_publishes_only_an_empty_page(self):
        with tempfile.TemporaryDirectory() as temp:
            out = Path(temp) / "current"
            page = out / "explorer.html"
            with patch.multiple(explorer, OUT_DIR=out, OUT_HTML=page, MUSIC_DIR="",
                                load_settings=unittest.mock.DEFAULT,
                                group_config=unittest.mock.DEFAULT), \
                 patch.object(launcher, "prepare_user_data"), \
                 patch.object(launcher, "find_active_session", return_value=None), \
                 patch.object(server, "run") as serve:
                explorer.group_config.return_value = explorer.group_defaults()
                launcher.main()
                page_html = page.read_text(encoding="utf-8")
                self.assertIn('"tracks": []', page_html)
                support_url = (explorer.TEMPLATE.parent / "support.html").resolve().as_uri()
                self.assertIn(f'src="{support_url}"', page_html)
                self.assertEqual(list(out.iterdir()), [page])
                self.assertFalse(serve.call_args.kwargs["autoscan"])

    def test_newer_map_with_old_icon_uri_refreshes_only_the_shell(self):
        with tempfile.TemporaryDirectory() as temp:
            page = Path(temp) / "explorer.html"
            payload = '{"tracks": [], "fixture": "preserve this"}'
            page.write_text(
                '<link rel="icon" href="file:///old-home/Sogravis%20Map.png">\n'
                f'<script>const DATA = {payload};</script>', encoding="utf-8")
            newer = explorer.TEMPLATE.stat().st_mtime + 30
            os.utime(page, (newer, newer))
            with patch.object(explorer, "OUT_HTML", page):
                self.assertTrue(explorer.refresh_map_shell())
                os.utime(page, (newer, newer))
                self.assertFalse(explorer.refresh_map_shell())
            text = page.read_text(encoding="utf-8")
            self.assertIn(payload, text)
            self.assertNotIn("file:///old-home/", text)

    def test_installed_storage_never_migrates_the_application_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            app = root / "app-files"
            runtime = app / "_internal"
            defaults = runtime / "app" / "defaults"
            defaults.mkdir(parents=True)
            (defaults / "config.env.example").write_text("MUSIC_DIR=\n")
            (app / "release-manifest.json").write_text("{}")
            state = root / "local"
            with patch.object(sys, "frozen", True, create=True), \
                 patch.dict(os.environ, {"LOCALAPPDATA": str(state), "SOGRAVIS_STORAGE_MODE": "portable"}):
                exe = app / "Sogravis Map.exe"
                data = user_paths.prepare_user_data(runtime, executable=exe)
                self.assertEqual(data, state / "Sogravis Map" / "user_data")
                self.assertEqual((data / "config" / ".env").read_text(), "MUSIC_DIR=\n")
                self.assertFalse((app / "user_data").exists())
                self.assertFalse((runtime / "user_data").exists())
    def test_frozen_scan_forwards_flags(self):
        with patch.object(sys, "argv", ["app.exe", "--sogravis-scan", "--rebuild-all"]), \
             patch.object(launcher, "prepare_user_data"), \
             patch.object(explorer, "load_settings"), patch.object(explorer, "main") as main:
            self.assertTrue(launcher.run_frozen_helper("--sogravis-scan"))
            main.assert_called_once_with(full_rebuild=True, force_analysis=True)

    def test_receipt_drives_explicit_wsl_command(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.dict(os.environ, {"LOCALAPPDATA": temp}), \
             patch.object(sys, "frozen", True, create=True), \
             patch.object(server, "_current_user_sid", return_value="S-1-test"), \
             patch.object(server, "_windows_tool", return_value=sys.executable), \
             patch.object(server, "_wsl_registration_matches", return_value=True):
            receipt = Path(temp) / "Sogravis Map" / "installer" / "wsl.json"
            receipt.parent.mkdir(parents=True)
            name = "SogravisEssentia-" + "a" * 32
            value = {"schema": 1, "phase": "ready", "name": name, "token": "b" * 32,
                     "sid": "S-1-test", "base_path": str(receipt.parent / "distro" / name)}
            receipt.write_text(json.dumps(value))
            cmd = server.tagger_command()
            self.assertEqual(cmd[:7], [sys.executable, "--distribution", name,
                                      "--user", "sogravis", "--cd", "/sogravis"])
            self.assertIn("/opt/essentia-models", cmd)
            value["phase"] = "imported"
            receipt.write_text(json.dumps(value))
            self.assertIsNone(server.tagger_command())

    def test_ffmpeg_never_falls_back_to_path(self):
        with tempfile.TemporaryDirectory() as temp, \
             patch.object(sys, "frozen", True, create=True), \
             patch.object(sys, "executable", str(Path(temp) / "app.exe")), \
             patch.object(explorer.shutil, "which", side_effect=AssertionError("PATH used")):
            self.assertIsNone(explorer.ffmpeg_executable())
            exe = Path(temp) / "bin" / "ffmpeg.exe"
            exe.parent.mkdir()
            exe.touch()
            self.assertEqual(explorer.ffmpeg_executable(), str(exe))

    def test_stop_targets_owned_distribution(self):
        with patch.object(sys, "frozen", True, create=True), \
             patch.object(server, "_installed_wsl_receipt", return_value={"name": "SogravisEssentia-123", "token": "secret"}), \
             patch.object(server, "_wsl_registration_matches", return_value=True), \
             patch.object(server.subprocess, "run") as run:
            run.return_value.stdout = "secret\n"
            config = server.Config(8765, tagger_cmd=["wsl.exe", "--distribution", "SogravisEssentia-123"])
            config.state, config.stage = "scanning", "tagger"
            self.assertTrue(config.stop_scan())
            self.assertEqual(run.call_args.args[0], ["wsl.exe", "--terminate", "SogravisEssentia-123"])


if __name__ == "__main__":
    unittest.main()
