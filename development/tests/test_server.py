"""Tests for the local reveal server: path validation and HTTP surface.

The validator is the security boundary. These tests exercise it with real
files in temp folders (including a junction that leaves the library) and then
run one HTTP smoke test on an ephemeral port with an injected opener, so no
Explorer window is ever launched and nothing inside MUSIC_DIR is touched.
"""
import csv
import json
import os
import shutil
import subprocess
import struct
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from app.backend import launcher, server as S


def key(path):
    return os.path.normcase(str(Path(path).resolve()))


class TestClientDisconnect(unittest.TestCase):
    def test_expected_disconnects_are_quiet(self):
        handler = object.__new__(S.Handler)
        for error in (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            with self.subTest(error=error), mock.patch.object(
                    S.BaseHTTPRequestHandler, "handle", side_effect=error):
                handler.handle()

    def test_other_errors_are_not_hidden(self):
        handler = object.__new__(S.Handler)
        with mock.patch.object(S.BaseHTTPRequestHandler, "handle", side_effect=ValueError("unexpected")):
            with self.assertRaisesRegex(ValueError, "unexpected"):
                handler.handle()


def wait_idle(case, cfg, timeout=10.0):
    """Wait for the scan worker to finish, then insist it really did."""
    end = time.monotonic() + timeout
    while time.monotonic() < end and (cfg.state == "scanning" or cfg.proc or cfg.stage):
        time.sleep(0.01)
    case.assertNotEqual(cfg.state, "scanning", "the scan worker never finished")
    case.assertIsNone(cfg.proc)
    case.assertEqual(cfg.stage, "")


class TestRevealPath(unittest.TestCase):
    def test_open_output_raises_folder_without_affecting_map_open(self):
        from unittest.mock import patch
        with patch.object(S.os, "startfile", create=True) as open_file, \
             patch.object(S, "_bring_to_front") as foreground:
            S._open_target(8765, "output")
            open_file.assert_called_once_with(S.X.OUT_CSV.parent.as_uri())
            foreground.assert_called_once_with(str(S.X.OUT_CSV.parent))
            open_file.reset_mock()
            foreground.reset_mock()
            S._open_target(8765, "map")
            open_file.assert_called_once_with(S.X.OUT_HTML.as_uri())
            foreground.assert_not_called()

    def test_activate_window_restores_and_attaches_to_foreground(self):
        class User32:
            def __init__(self):
                self.foreground = 10
                self.calls = []

            def GetForegroundWindow(self):
                return self.foreground

            def GetWindowThreadProcessId(self, hwnd, _):
                return {10: 1, 20: 2}[hwnd]

            def AttachThreadInput(self, current, other, attach):
                self.calls.append(("attach", current, other, attach))
                return True

            def ShowWindow(self, hwnd, command):
                self.calls.append(("restore", hwnd, command))
                return True

            def SetWindowPos(self, hwnd, after, x, y, cx, cy, flags):
                self.calls.append(("raise", hwnd, flags))
                return True

            def BringWindowToTop(self, hwnd):
                self.calls.append(("top", hwnd))
                return True

            def SetForegroundWindow(self, hwnd):
                self.calls.append(("foreground", hwnd))
                self.foreground = hwnd
                return True

            def SetActiveWindow(self, hwnd):
                self.calls.append(("active", hwnd))
                return hwnd

        class Kernel32:
            def GetCurrentThreadId(self):
                return 3

        user32 = User32()
        self.assertTrue(S._activate_window(20, user32, Kernel32()))
        self.assertIn(("restore", 20, 9), user32.calls)
        self.assertIn(("raise", 20, 0x0043), user32.calls)
        self.assertIn(("foreground", 20), user32.calls)
        self.assertIn(("attach", 3, 1, False), user32.calls)
        self.assertIn(("attach", 3, 2, False), user32.calls)
    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="clap_reveal_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.music = self.base / "music"
        self.music.mkdir()
        self.good = self.music / "Track One.mp3"
        self.good.write_bytes(b"audio")
        self.outside = self.base / "outside.mp3"
        self.outside.write_bytes(b"audio")
        self.allowed = {key(self.good)}

    def check(self, candidate, allowed=None):
        return S.valid_reveal_path(
            candidate, allowed if allowed is not None else self.allowed, str(self.music))

    def test_inside_and_listed_is_allowed(self):
        path, reason = self.check(str(self.good))
        self.assertEqual(reason, "")
        self.assertEqual(key(path), key(self.good))

    def test_hdrop_payload_contains_unicode_paths_and_double_terminator(self):
        names = [str(self.good), str(self.music / "音楽.wav")]
        payload = S._hdrop_payload(names)
        pfiles, x, y, nonclient, wide = struct.unpack_from("<IiiII", payload)
        self.assertEqual((pfiles, x, y, nonclient, wide), (20, 0, 0, 0, 1))
        strings = payload[pfiles:].decode("utf-16le")
        self.assertEqual(strings, "\0".join(names) + "\0\0")

    def test_clipboard_writer_sets_hdrop_and_copy_effect(self):
        import ctypes

        class FakeFunction:
            def __init__(self, function):
                self.function = function
            def __call__(self, *args):
                return self.function(*args)

        class FakeKernel:
            def __init__(self):
                self.buffers = {}
            def allocate(self, flags, size):
                buffer = ctypes.create_string_buffer(size)
                handle = ctypes.addressof(buffer)
                self.buffers[handle] = buffer
                return handle
            def free(self, handle):
                self.buffers.pop(handle, None)
                return None
            def function(self, name, function):
                setattr(self, name, FakeFunction(function))

        kernel = FakeKernel()
        kernel.function("GlobalAlloc", kernel.allocate)
        kernel.function("GlobalLock", lambda handle: handle)
        kernel.function("GlobalUnlock", lambda handle: True)
        kernel.function("GlobalFree", kernel.free)
        class FakeUser:
            def __init__(self):
                self.data = {}
                self.closed = False
            def set_data(self, format_id, handle):
                self.data[format_id] = bytes(kernel.buffers[handle])
                return handle
        user = FakeUser()
        user.function = lambda name, fn: setattr(user, name, FakeFunction(fn))
        for name, fn in (
            ("OpenClipboard", lambda owner: True),
            ("EmptyClipboard", lambda: True),
            ("CloseClipboard", lambda: setattr(user, "closed", True) or True),
            ("SetClipboardData", user.set_data),
            ("RegisterClipboardFormatW", lambda name: 0xC000),
        ):
            user.function(name, fn)
        paths = [str(self.good), str(self.music / "音楽.wav")]
        fake_windll = types.SimpleNamespace(kernel32=kernel, user32=user)
        with mock.patch.object(ctypes, "windll", fake_windll):
            self.assertTrue(S.copy_files_to_clipboard(paths))
        self.assertEqual(user.data[15], S._hdrop_payload(paths))
        self.assertEqual(user.data[0xC000], (1).to_bytes(4, "little"))
        self.assertTrue(user.closed)

    def test_case_difference_is_allowed(self):
        path, reason = self.check(str(self.good).upper())
        self.assertEqual(reason, "")
        self.assertEqual(key(path), key(self.good))

    def test_outside_file_is_refused(self):
        path, reason = self.check(str(self.outside))
        self.assertIsNone(path)
        self.assertEqual(reason, "not in the current map")

    def test_outside_file_is_refused_even_if_listed(self):
        # Defence in depth: a tampered CSV must not make an outside path valid.
        allowed = self.allowed | {key(self.outside)}
        path, reason = self.check(str(self.outside), allowed)
        self.assertIsNone(path)
        self.assertEqual(reason, "outside the library")

    def test_dotdot_escape_is_refused(self):
        candidate = self.music / ".." / "outside.mp3"
        path, reason = self.check(str(candidate))
        self.assertIsNone(path)

    def test_listed_file_reached_through_dotdot_is_refused(self):
        # Even with the outside file in `allowed`, traversal resolves outside.
        allowed = {key(self.outside)}
        candidate = self.music / ".." / "outside.mp3"
        path, reason = self.check(str(candidate), allowed)
        self.assertIsNone(path)
        self.assertEqual(reason, "outside the library")

    def test_relative_path_is_refused(self):
        path, reason = self.check("Track One.mp3")
        self.assertIsNone(path)
        self.assertEqual(reason, "not absolute")

    def test_missing_file_is_refused(self):
        path, reason = self.check(str(self.music / "nope.mp3"))
        self.assertIsNone(path)
        self.assertEqual(reason, "missing or unresolvable")

    def test_directory_is_refused(self):
        path, reason = self.check(str(self.music))
        self.assertIsNone(path)
        self.assertEqual(reason, "not a file")

    def test_empty_and_bad_types_are_refused(self):
        for value in ("", "   ", None, 123, {"path": "x"}):
            with self.subTest(value=value):
                path, reason = self.check(value)
                self.assertIsNone(path)
                self.assertTrue(reason)

    def test_nul_byte_is_refused(self):
        path, reason = self.check(str(self.good) + "\x00.txt")
        self.assertIsNone(path)
        self.assertEqual(reason, "invalid character")

    def test_file_in_library_but_not_in_csv_is_refused(self):
        stray = self.music / "notes.txt"
        stray.write_text("not in the map", encoding="utf-8")
        path, reason = self.check(str(stray))
        self.assertIsNone(path)
        self.assertEqual(reason, "not in the current map")

    def test_unc_path_is_refused(self):
        path, reason = self.check(r"\\server\share\evil.mp3")
        self.assertIsNone(path)
        self.assertTrue(reason)

    def test_second_root_is_allowed(self):
        extra = self.base / "extra"
        extra.mkdir()
        track = extra / "bonus.mp3"
        track.write_bytes(b"audio")
        path, reason = S.valid_reveal_path(str(track), {key(track)},
                                           [str(self.music), str(extra)])
        self.assertEqual(reason, "")
        self.assertEqual(key(path), key(track))

    def test_file_outside_every_root_is_refused(self):
        extra = self.base / "elsewhere"
        extra.mkdir()
        path, reason = S.valid_reveal_path(str(self.outside), {key(self.outside)},
                                           [str(self.music), str(extra)])
        self.assertIsNone(path)
        self.assertEqual(reason, "outside the library")

    def test_junction_leaving_the_library_is_refused(self):
        target = self.base / "elsewhere"
        target.mkdir()
        evil = target / "evil.mp3"
        evil.write_bytes(b"audio")
        link = self.music / "link"
        made = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                              capture_output=True, text=True)
        if made.returncode != 0:
            self.skipTest("junction creation not permitted here")
        allowed = self.allowed | {key(evil)}   # worst case: CSV says it is fine
        path, reason = self.check(str(link / "evil.mp3"), allowed)
        self.assertIsNone(path)
        self.assertEqual(reason, "outside the library")


class TestHttpSurface(unittest.TestCase):
    def test_quick_list_preferences_round_trip(self):
        root = self.base / "quick-list"
        tracks = json.dumps([f"{i:032x}" for i in range(2500)])
        values = {"sogravisQuickList": tracks, "sogravisVol": "0.8"}

        def preferences(body, origin="null"):
            return self._with_origin("/api/preferences", origin, "POST", body)

        with mock.patch.object(S.X, "USER_DATA", root):
            self.assertEqual(preferences({"values": values}, "https://example.org")[0], 403)
            self.assertEqual(preferences({"values": values})[0], 200)
            status, body, _ = preferences({"read": True})
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(body)["values"], values)
            self.assertEqual(preferences({"values": {"sogravisVol": tracks}})[0], 400)
            self.assertEqual(json.loads(preferences({"read": True})[1])["values"], values)

    def test_default_mood_profile_is_read_live_and_never_listed_twice(self):
        folder = self.base / "profile-default" / "profiles" / "moods"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "Default.json"
        groups = S.X.group_defaults()
        groups[0]["name"] = "Replacement Default"
        path.write_text(json.dumps(groups), encoding="utf-8")
        def profile(action, **data):
            return self._with_origin("/api/profiles", "null", "POST",
                                     {"kind": "mood", "action": action, **data})
        with mock.patch.object(S.X, "USER_DATA", folder.parent.parent):
            self.assertEqual(json.loads(profile("list")[1])["names"], [])
            self.assertEqual(json.loads(profile("load", name="Default")[1])["value"], groups)
            self.assertEqual(profile("delete", name="Default")[0], 400)
            self.assertEqual(profile("save", name="Default", value=groups)[0], 400)
            path.write_text("not json", encoding="utf-8")
            result = json.loads(profile("load", name="Default")[1])
            self.assertEqual(result["value"], S.X.group_defaults())
            self.assertIn("Default.json", result["warning"])
            path.unlink()
            result = json.loads(profile("load", name="Default")[1])
            self.assertEqual(result["value"], S.X.group_defaults())
            self.assertFalse(path.exists())

    def test_map_profile_rename_is_scoped_and_does_not_overwrite(self):
        root = self.base / "profile-rename"
        folder = root / "profiles" / "maps"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "Original.json").write_text('{"keep": true}', encoding="utf-8")
        (folder / "Existing.json").write_text('{"other": true}', encoding="utf-8")
        def rename(name, new_name, origin="null"):
            return self._with_origin("/api/profiles", origin, "POST", {"kind": "map", "action": "rename", "name": name, "new_name": new_name})[0]
        with mock.patch.object(S.X, "USER_DATA", root):
            self.assertEqual(rename("Original", "Changed", "https://example.org"), 403)
            self.assertEqual(rename("Original", "Existing"), 409)
            self.assertEqual(rename("Original", "../escape"), 400)
            self.assertEqual(rename("Original", "Changed"), 200)
            self.assertFalse((folder / "Original.json").exists())
            self.assertEqual(json.loads((folder / "Changed.json").read_text()), {"keep": True})
            self.assertEqual(json.loads((folder / "Existing.json").read_text()), {"other": True})

    def test_profile_name_limits_and_legacy_map_operations(self):
        root = self.base / "profile-limits"
        maps = root / "profiles" / "maps"
        maps.mkdir(parents=True)
        settings = {"k": 1, "ox": 0, "oy": 0, "opacity": 1, "width": 300,
                    "recent": 0, "query": "", "vocals": "all", "group": "", "sort": ""}
        legacy = "L" * 48
        (maps / (legacy + ".json")).write_text(json.dumps(settings), encoding="utf-8")
        (maps / "Keep.json").write_text("sentinel", encoding="utf-8")

        def profile(kind, action, **data):
            return self._with_origin("/api/profiles", "null", "POST",
                                     {"kind": kind, "action": action, **data})

        with mock.patch.object(S.X, "USER_DATA", root):
            self.assertEqual(profile("map", "save", name="A" * 40, value=settings)[0], 200)
            for invalid in ("", "B" * 41, "B" * 49):
                for action, data in (("save", {"name": invalid, "value": settings}),
                                     ("rename", {"name": "A" * 40, "new_name": invalid})):
                    status, body, _ = profile("map", action, **data)
                    self.assertEqual(status, 400)
                    expected = "1–40" if not invalid else "Map profile names can be up to 40 characters."
                    self.assertIn(expected, json.loads(body)["error"])
            self.assertEqual(profile("map", "save", name="B" * 41, value=settings, overwrite=True)[0], 400)
            self.assertEqual(profile("map", "rename", name="A" * 40, new_name="B" * 41)[0], 400)
            self.assertEqual(profile("map", "rename", name="A" * 40, new_name="C" * 40)[0], 200)
            self.assertEqual(profile("map", "load", name=legacy)[0], 200)
            self.assertEqual(profile("map", "save", name=legacy, value=settings, overwrite=True)[0], 200)
            self.assertEqual(profile("map", "rename", name=legacy, new_name="Renamed")[0], 200)
            self.assertEqual(profile("map", "delete", name="Renamed")[0], 200)
            (maps / (legacy + ".json")).write_text(json.dumps(settings), encoding="utf-8")
            for bad in ("../Keep", "Default", "CON"):
                self.assertEqual(profile("map", "delete", name=bad)[0], 400)
                self.assertEqual(profile("map", "rename", name=legacy, new_name=bad)[0], 400)
            self.assertEqual(profile("map", "delete", name=legacy)[0], 200)
            self.assertEqual((maps / "Keep.json").read_text(encoding="utf-8"), "sentinel")
            self.assertTrue((maps / (("C" * 40) + ".json")).is_file())
            groups = S.X.group_defaults()
            self.assertEqual(profile("mood", "save", name="M" * 48, value=groups)[0], 200)
            self.assertEqual(profile("mood", "save", name="M" * 49, value=groups)[0], 400)

    def test_map_profile_windows_names_and_unsafe_inputs(self):
        root = self.base / "profile-windows-names"
        settings = {"k": 1, "ox": 0, "oy": 0, "opacity": 1, "width": 300,
                    "recent": 0, "query": "", "vocals": "all", "group": "", "sort": ""}

        def profile(action, **data):
            return self._with_origin("/api/profiles", "null", "POST",
                                     {"kind": "map", "action": action, **data})

        with mock.patch.object(S.X, "USER_DATA", root):
            original, renamed = "_音楽.v1", " Žemė & jazz! (2).mix"
            self.assertEqual(profile("save", name=original, value=settings)[0], 200)
            self.assertEqual(json.loads(profile("load", name=original)[1])["value"], settings)
            self.assertEqual(profile("save", name=renamed, value=settings)[0], 200)
            self.assertEqual(profile("rename", name=original, new_name=renamed)[0], 409)
            self.assertEqual(profile("save", name=original, value=settings)[0], 409)
            self.assertEqual(profile("delete", name=renamed)[0], 200)
            self.assertEqual(profile("rename", name=original, new_name=renamed)[0], 200)
            self.assertEqual(json.loads(profile("load", name=renamed)[1])["value"], settings)
            for bad in ("", ".", "..", "../escape", r"..\escape", "CON.txt", "com1.foo",
                        "LPT².log", "NUL", "default", "name.", "name ", "a/b", "a\\b",
                        'a<b', 'a>b', 'a:b', 'a"b', "a|b", "a?b", "a*b", "a\x00b",
                        "a\x1fb", "a\x7fb", "X" * 49):
                with self.subTest(name=bad):
                    for action in ("save", "load", "delete"):
                        self.assertEqual(profile(action, name=bad, value=settings)[0], 400)
                    self.assertEqual(profile("rename", name=renamed, new_name=bad)[0], 400)
            self.assertEqual(profile("delete", name=renamed)[0], 200)
            self.assertEqual(profile("save", name="missing", value=settings, overwrite=True)[0], 409)
            groups = S.X.group_defaults()
            self.assertEqual(self._with_origin("/api/profiles", "null", "POST",
                             {"kind": "mood", "action": "save", "name": "_音楽", "value": groups})[0], 400)

    def test_desktop_shortcut_requires_file_origin(self):
        with mock.patch.object(S, "create_desktop_shortcut") as create:
            self.assertEqual(self._with_origin("/api/desktop-shortcut", "https://example.com",
                                               "POST", {})[0], 403)
            create.assert_not_called()
            self.assertEqual(self._with_origin("/api/desktop-shortcut", "null", "POST", {})[0], 200)
            create.assert_called_once()

    def test_delete_profile_is_scoped_and_preserves_default(self):
        from unittest.mock import patch
        folder = self.base / "profile-delete" / "profiles" / "moods"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "Current Moods.json").write_text("[]", encoding="utf-8")
        def post(body, origin):
            req = urllib.request.Request(self._url("/api/profiles"), json.dumps(body).encode(),
                                         headers={"Origin": origin})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status
            except urllib.error.HTTPError as e:
                return e.code
        with patch.object(S.X, "USER_DATA", folder.parent.parent):
            body = {"kind":"mood","action":"delete","name":"Current Moods"}
            self.assertEqual(post(body, "https://example.org"), 403)
            self.assertEqual(post(dict(body,name="Default"), "null"), 400)
            self.assertTrue((folder / "Current Moods.json").exists())
            self.assertEqual(post(body, "null"), 200)
            self.assertFalse((folder / "Current Moods.json").exists())
            self.assertEqual(post(body, "null"), 400)
            self.assertEqual(post({"kind":"mood","action":"save","name":"Current Moods",
                                   "overwrite":True,"value":[]}, "null"), 409)
            self.assertFalse((folder / "Current Moods.json").exists())
    @classmethod
    def setUpClass(cls):
        cls.base = Path(tempfile.mkdtemp(prefix="clap_http_"))
        cls.music = cls.base / "music"
        cls.music.mkdir()
        cls.good = cls.music / "Track One.mp3"
        cls.good.write_bytes(b"audio")
        cls.outside = cls.base / "outside.mp3"
        cls.outside.write_bytes(b"audio")
        cls.opened = []
        cls.pick = []          # folder picker results, consumed by the fake
        cls.pick_calls = []    # (initial, title) the fake picker was given
        cls.scans = []
        cls.srv, cls.cfg = S.build_server(0, idle_seconds=0)
        cls.cfg.allowed = {key(cls.good)}
        cls.cfg.music_dir = str(cls.music)
        cls.cfg.env_path = cls.base / ".env"       # never the real .env
        cls.cfg.opener = cls.opened.append
        cls.cfg.picker = cls.fake_picker
        cls.cfg.start_scan = lambda: (cls.scans.append(1) or
                                      setattr(cls.cfg, "state", "scanning") or True)
        cls.port = cls.cfg.port
        cls.thread = threading.Thread(target=cls.srv.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.cfg.exit.set()
        cls.srv.shutdown()
        cls.srv.server_close()
        shutil.rmtree(cls.base, True)

    @classmethod
    def fake_picker(cls, initial="", title=""):
        cls.pick_calls.append((initial, title))
        return cls.pick.pop() if cls.pick else ""

    def setUp(self):
        self.cfg.state = "idle"

    def _url(self, path):
        return f"http://127.0.0.1:{self.port}{path}"

    def _get(self, path):
        return urllib.request.urlopen(self._url(path), timeout=5)

    def _post(self, path, payload="", raw=False):
        data = payload if raw else json.dumps(payload).encode("utf-8")
        if raw and isinstance(payload, str):
            data = payload.encode("utf-8")
        req = urllib.request.Request(self._url(path), data=data, method="POST",
                                     headers={"Content-Type": "text/plain;charset=UTF-8"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def test_named_archives_are_portable_and_do_not_switch_until_confirmed(self):
        import numpy as np
        from app.core import portable_map

        base = self.base / "named-archives"
        data, cache = base / "data", base / "cache"
        current, config = base / "maps" / "current", base / "config"
        roots = [base / "music-A", base / "music-B"]
        for folder in [data, cache, current, config, *roots]:
            folder.mkdir(parents=True, exist_ok=True)
        env = config / ".env"
        env.write_text("MUSIC_DIR=" + str(roots[0]) + "\nOTHER=keep\n", encoding="utf-8")
        moods = [{"id": "local", "name": "Local mood", "color": "#123456",
                  "labels": {}, "genres": [], "keywords": ["track"]}]
        moods_path = data / "moods.json"
        moods_path.write_text(json.dumps(moods), encoding="utf-8")
        groups = S.X.group_defaults()
        names = [group["name"] for group in groups]
        view = {"k": 1, "ox": 0, "oy": 0, "opacity": 1, "width": 300,
                "recent": 0, "query": "", "vocals": "all", "group": "", "sort": ""}
        updated_view = dict(view, k=2, query="ambient")
        snapshots, embeddings = [], []
        for i, root in enumerate(roots):
            rows, cached = [], {}
            for j in range(2):
                track = root / ("track-%d-%d.mp3" % (i, j))
                track.write_bytes(bytes([i * 2 + j + 1]) * 100)
                stat = track.stat()
                vector = np.zeros(512, dtype=np.float32)
                vector[i * 2 + j] = 1
                scores = {name: 0.1 for name in names}
                rows.append(dict(path=str(track), trackId="track-%d-%d" % (i, j),
                           x=0.2 + i * 0.5, y=0.3 + i * 0.4, source="clap",
                           vocals="instrumental", confidence=None, voice_prob=None,
                           genre="ambient", tags=[names[0]], best_tag=names[0],
                           best_z=0.0, best_cos=0.1, z=scores, cos=scores,
                           vocal_score=0.0, vocal_cos=-0.8, addition_age=i, override={},
                           essentia_mood="", essentia_genre="", essentia_styles="",
                           essentia_instruments="", essentia_genre_score="",
                           essentia_confidence=""))
                cached[str(track)] = (stat.st_mtime_ns, stat.st_size, vector)
            snapshots.append({"tracks": rows, "groups": groups})
            embeddings.append(cached)
        original_audio = {p: p.read_bytes() for root in roots for p in root.iterdir()}
        def post(route, **payload):
            status, body, _ = self._with_origin(route, "null", "POST", payload)
            return status, json.loads(body)
        def saved(action, **payload):
            return post("/api/saved-maps", action=action, **payload)
        patches = dict(USER_DATA=base, BASE_DIR=base, DATA_DIR=data, CACHE_DIR=cache,
                       CACHE=cache / "embeddings.npz", OUT_CSV=current / "clap_ranked.csv",
                       OUT_HTML=current / "explorer.html", LAYOUT_STATE=data / "coordinates" / "layout.json",
                       TAGS_JSON=data / "essentia_tags.json", MOODS_PATH=moods_path,
                       MAP_BACKUP_DIR=data / "map-import-backups")
        old_env = dict(os.environ)
        try:
            with mock.patch.multiple(S.X, **patches), \
                 mock.patch.object(self.cfg, "env_path", env), \
                 mock.patch.object(self.cfg, "csv_path", current / "clap_ranked.csv"), \
                 mock.patch.object(self.cfg, "music_dir", str(roots[0])), \
                 mock.patch.object(self.cfg, "map_transfer", None), \
                 mock.patch.object(self.cfg, "refresh"), \
                 mock.patch.object(self.cfg, "picker", return_value=""):
                self.assertEqual(self._with_origin("/api/saved-maps", "https://example.org", "POST", {"action": "list"})[0], 403)
                self.assertEqual(saved("list"), (200, {"names": []}))
                for i, name in enumerate(("A", "B")):
                    self.cfg.music_dir = str(roots[i])
                    env.write_text("MUSIC_DIR=" + str(roots[i]) + "\nOTHER=keep\n", encoding="utf-8")
                    with mock.patch.object(S.X, "saved_map", return_value=snapshots[i]), \
                         mock.patch.object(S.X, "load_cache", return_value=embeddings[i]), \
                         mock.patch.object(S.X, "load_essentia", return_value=({}, {})):
                        self.assertEqual(saved("save", name=name, **({"view": view} if i == 0 else {}))[0], 200)
                        if i == 0:
                            self.assertNotEqual(saved("save", name=name)[0], 200)
                            self.assertEqual(saved("save", name=name, replace=True, view=updated_view)[0], 200)
                            self.assertEqual(saved("save", name=name, replace=True, view={"k": 1})[0], 400)
                self.assertCountEqual(saved("list")[1]["names"], ["A", "B"])
                self.assertEqual(saved("rename", name="A", newName="Renamed")[0], 200)
                self.assertEqual(saved("rename", name="B", newName="b")[0], 200)
                self.assertCountEqual(saved("list")[1]["names"], ["Renamed", "b"])
                self.assertEqual(saved("rename", name="b", newName="B")[0], 200)
                for unsafe in ("../escape", "bad/name", "CON", "bad."):
                    self.assertNotEqual(saved("save", name=unsafe)[0], 200)
                    self.assertNotEqual(saved("rename", name="Renamed", newName=unsafe)[0], 200)
                before = (env.read_bytes(), moods_path.read_bytes())
                status, preview = saved("preview", name="Renamed")
                self.assertEqual(status, 200, preview)
                self.assertEqual(preview["roots"], [str(roots[0])])
                self.assertEqual(preview["tracks"], 2)
                self.assertEqual(preview["view"], updated_view)
                named_data = (base / "exports" / "maps" / "Renamed.json").read_bytes()
                self.assertEqual(json.loads(named_data)["view"], updated_view)
                request = urllib.request.Request(
                    self._url("/api/map-import-preview"), named_data,
                    headers={"Origin": "null"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    ordinary_preview = json.load(response)
                self.assertEqual(ordinary_preview["tracks"], 2)
                self.assertNotIn("view", ordinary_preview)
                status, preview = saved("preview", name="Renamed")
                self.assertEqual(status, 200)
                token = preview["token"]
                self.assertEqual(post("/api/map-import-folder", token=token, index=0)[1]["cancelled"], True)
                self.assertEqual(before, (env.read_bytes(), moods_path.read_bytes()))
                self.assertEqual(post("/api/map-import", token="invalid")[0], 400)
                self.assertEqual(post("/api/map-import", token=token)[0], 200)
                imported = S.X.saved_map()
                self.assertEqual(imported["tracks"][0]["trackId"], "track-0-0")
                self.assertAlmostEqual(imported["tracks"][0]["x"], snapshots[0]["tracks"][0]["x"])
                self.assertAlmostEqual(imported["tracks"][0]["y"], snapshots[0]["tracks"][0]["y"])
                self.assertEqual(imported["groups"], moods)
                self.assertEqual(moods_path.read_bytes(), before[1])
                self.assertEqual(self.cfg.music_dir, str(roots[0]))
                self.assertIn("OTHER=keep", env.read_text(encoding="utf-8"))
                status, preview = saved("preview", name="B")
                self.assertEqual(status, 200)
                self.assertIsNone(preview["view"])
                self.assertEqual(post("/api/map-import", token=preview["token"])[0], 200)
                imported = S.X.saved_map()
                self.assertEqual(imported["tracks"][0]["trackId"], "track-1-0")
                self.assertAlmostEqual(imported["tracks"][0]["x"], snapshots[1]["tracks"][0]["x"])
                self.assertEqual(imported["groups"], moods)
                self.assertEqual(self.cfg.music_dir, str(roots[1]))
                status, shared, _ = self._with_origin("/api/map-export", "null")
                self.assertEqual(status, 200, shared)
                shared_bundle = portable_map.read_archive(shared.encode("utf-8"), S.X)
                self.assertEqual(shared_bundle["roots"], [str(roots[1])])
                self.assertEqual(shared_bundle["tracks"][0]["track"]["trackId"], "track-1-0")
                request = urllib.request.Request(
                    self._url("/api/map-import-preview"), shared.encode("utf-8"),
                    headers={"Origin": "null"})
                with urllib.request.urlopen(request, timeout=5) as response:
                    self.assertEqual(json.load(response)["tracks"], 2)
                self.assertEqual(saved("delete", name="Renamed")[0], 200)
                self.assertEqual(saved("list")[1]["names"], ["B"])
                self.assertNotEqual(saved("preview", name="Renamed")[0], 200)
                self.assertEqual(original_audio, {p: p.read_bytes() for root in roots for p in root.iterdir()})
        finally:
            os.environ.clear()
            os.environ.update(old_env)

    def test_group_save_validates_origin_and_submits_one_draft(self):
        from unittest.mock import patch
        groups = S.X.group_defaults()
        for origin, draft, expected in (("https://example.org", groups, 403),
                                        ("null", [], 400), ("null", groups, 202)):
            req = urllib.request.Request(self._url("/api/groups"), json.dumps(draft).encode(),
                                         headers={"Origin": origin})
            with patch.object(self.cfg, "start_scan", return_value=True) as start:
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        status = response.status
                except urllib.error.HTTPError as error:
                    status = error.code
                self.assertEqual(status, expected)
                if expected == 202:
                    start.assert_called_once_with(groups)
                else:
                    start.assert_not_called()

    def test_rebuild_endpoints_require_file_origin_and_distinguish_full_analysis(self):
        from unittest.mock import patch
        groups = S.X.group_defaults()
        for origin, payload, expected in (("https://example.org", groups, 403),
                                          ("null", [], 400), ("null", groups, 202)):
            req = urllib.request.Request(
                self._url("/api/rebuild"), json.dumps(payload).encode(),
                headers={"Origin": origin})
            with patch.object(self.cfg, "start_scan", return_value=True) as start:
                try:
                    with urllib.request.urlopen(req, timeout=5) as response:
                        status = response.status
                except urllib.error.HTTPError as error:
                    status = error.code
                self.assertEqual(status, expected)
                if expected == 202:
                    start.assert_called_once_with(groups, full_rebuild=True)
                else:
                    start.assert_not_called()
        with patch.object(self.cfg, "start_scan", return_value=True) as start:
            self.assertEqual(self._with_origin("/api/full-rebuild", "https://example.org", "POST", groups)[0], 403)
            self.assertEqual(self._with_origin("/api/full-rebuild", "null", "POST", groups)[0], 202)
            start.assert_called_once_with(groups, full_rebuild=True, force_analysis=True)

    def test_map_transfer_routes_validate_origin_and_accept_many_to_one_folders(self):
        roots = [str(self.base / name) for name in ("old-A", "old-B", "old-C")]
        existing = Path(roots[1])
        existing.mkdir(exist_ok=True)
        preview = {"roots": roots, "tracks": [1, 2, 3]}
        with mock.patch("app.core.portable_map.read_archive", return_value=preview), \
             mock.patch.object(self.cfg, "map_transfer", None), \
             mock.patch.object(self.cfg, "picker", return_value=str(existing.resolve())) as picker, \
             mock.patch.object(self.cfg, "music_dir", str(self.music)), \
             mock.patch.object(self.cfg, "scanned_at", 0.0), \
             mock.patch.object(self.cfg, "summary", ""), \
             mock.patch.object(self.cfg, "refresh"), \
             mock.patch("app.core.portable_map.install", return_value={"matched": 3, "unmatched": 0}) as install:
            self.assertEqual(self._with_origin("/api/map-export", "https://example.org")[0], 403)
            self.assertEqual(self._with_origin("/api/map-import", "https://example.org", "POST", {})[0], 403)
            req = urllib.request.Request(self._url("/api/map-import-preview"), b"archive", headers={"Origin": "null"})
            with urllib.request.urlopen(req, timeout=5) as response:
                body = json.load(response)
            self.assertEqual(body["selections"], [None, str(existing.resolve()), None])
            picker.assert_not_called()
            install.assert_not_called()
            token = body["token"]
            for index in (0, 2):
                self.assertEqual(self._with_origin("/api/map-import-folder", "null", "POST",
                                                   {"token": token, "index": index})[0], 200)
            self.assertEqual(self._with_origin("/api/map-import", "null", "POST", {"token": token})[0], 200)
            self.assertEqual(install.call_args.args[2], [str(existing.resolve())])

    def test_track_overrides_round_trip(self):
        from unittest.mock import patch
        folder = self.base / "edits"
        folder.mkdir(exist_ok=True)
        path = str(self.good)
        (folder/"additions.json").write_text(json.dumps({"ids":{path:"fixture-id"}}))
        def call(body, origin="null"):
            req = urllib.request.Request(self._url("/api/track-overrides"), json.dumps(body).encode(),
                                         headers={"Origin": origin})
            try:
                with urllib.request.urlopen(req, timeout=5) as r:
                    return r.status, json.load(r)
            except urllib.error.HTTPError as e:
                return e.code, json.load(e)
        with patch.object(self.cfg, "override_path", folder/"track-overrides.json"), patch.object(self.cfg, "state","idle"):
            edit = {"path":path, "field":"userVocal", "value":"vocals"}
            self.assertEqual(call(edit, "https://example.org")[0], 403)
            self.assertEqual(call(dict(edit,path=str(self.outside)))[0], 400)
            self.assertEqual(call(edit)[1]["override"], {"userVocal":"vocals"})
            gid = S.X.group_config()[0]["id"]
            self.assertEqual(call(dict(edit,field="userGroup",value=gid))[0], 200)
            self.assertEqual(call({"read":True})[1]["overrides"]["fixture-id"], {"userGroup":gid,"userVocal":"vocals"})
            self.assertEqual(call(dict(edit,field="restore",value=None))[1]["override"], {})
            self.assertEqual(call({"read":True})[1]["overrides"], {})
            fixture = {"fixture-id":{"userVocal":"vocals"}, "other-id":{"userGroup":gid}}
            self.cfg.override_path.write_text(json.dumps(fixture), encoding="utf-8")
            self.assertEqual(call({"resetAll":True}, "https://example.org")[0], 403)
            self.assertEqual(call({"resetAll":1})[0], 400)
            with patch.object(self.cfg, "state", "scanning"):
                self.assertEqual(call({"resetAll":True})[0], 409)
            self.assertEqual(call({"read":True})[1]["overrides"], fixture)
            self.assertEqual(call({"resetAll":True}), (200, {"ok":True,"cleared":2}))
            self.assertEqual(json.loads(self.cfg.override_path.read_text(encoding="utf-8")), {})
            self.assertEqual(call({"resetAll":True})[1]["cleared"], 0)

    def test_root_serves_a_pointer_page(self):
        with self._get("/") as r:
            body = r.read().decode("utf-8")
        self.assertEqual(r.status, 200)
        self.assertIn("Music Explorer server", body)
        self.assertIn("maps/current/explorer.html", body)
        self.assertNotIn("Scan library", body)   # the panel lives in the map now

    def test_status_is_json(self):
        with self._get("/api/status") as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertIn("state", data)
        self.assertIn("tracks", data)
        # The map only trusts a server that identifies itself.
        self.assertEqual(data["app"], "music-explorer")

    def test_unknown_route_is_404(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._get("/nope")
        self.assertEqual(cm.exception.code, 404)

    def test_reveal_outside_path_is_400(self):
        status, body, _ = self._post("/api/reveal", {"path": str(self.outside)})
        self.assertEqual(status, 400)
        self.assertIn("not in the current map", body)
        self.assertEqual(self.opened, [])

    def test_reveal_valid_path_calls_the_opener(self):
        status, _, _ = self._post("/api/reveal", {"path": str(self.good)})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.opened), 1)
        self.assertEqual(key(self.opened[0]), key(self.good))

    def test_copy_files_validates_selection_before_writing_clipboard(self):
        with mock.patch.object(S, "copy_files_to_clipboard", return_value=True) as copy:
            status, body, _ = self._with_origin(
                "/api/copy-files", "null", "POST", {"paths": [str(self.good)]})
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "copied": 1})
        copy.assert_called_once_with([str(self.good.resolve())])

    def test_copy_files_rejects_entire_selection_if_any_track_is_invalid(self):
        with mock.patch.object(S, "copy_files_to_clipboard") as copy:
            status, body, _ = self._with_origin(
                "/api/copy-files", "null", "POST",
                {"paths": [str(self.good), str(self.outside)]})
        self.assertEqual(status, 400)
        self.assertIn("not in the current map", json.loads(body)["error"])
        copy.assert_not_called()

    def test_copy_files_requires_selection_and_file_page_origin(self):
        with mock.patch.object(S, "copy_files_to_clipboard") as copy:
            self.assertEqual(self._with_origin(
                "/api/copy-files", "null", "POST", {"paths": []})[0], 400)
            self.assertEqual(self._with_origin(
                "/api/copy-files", "https://example.com", "POST",
                {"paths": [str(self.good)]})[0], 403)
        copy.assert_not_called()

    def test_reveal_reports_an_opener_refusal(self):
        self.cfg.opener = lambda p: False
        try:
            status, body, _ = self._post("/api/reveal", {"path": str(self.good)})
        finally:
            self.cfg.opener = self.opened.append
        self.assertEqual(status, 500)
        self.assertIn("did not accept", json.loads(body)["error"])

    def test_fallback_command_quotes_only_the_path(self):
        path = r"C:\Music & Stuff (VEGAS)\Track One.mp3"
        cmd = S.reveal_command(path)
        self.assertTrue(cmd.startswith('explorer.exe /select,"'))
        self.assertTrue(cmd.endswith('"'))
        # Quoting the whole `/select,<path>` token is what made Explorer open
        # Documents instead of selecting the file.
        self.assertNotIn('"/select,', cmd)

    def test_reveal_rejects_non_json(self):
        status, body, _ = self._post("/api/reveal", "not json", raw=True)
        self.assertEqual(status, 400)
        self.assertIn("JSON object", body)

    def test_reveal_is_post_only(self):
        with self.assertRaises(urllib.error.HTTPError) as cm:
            self._get("/api/reveal")
        self.assertEqual(cm.exception.code, 404)

    def test_cors_preflight(self):
        req = urllib.request.Request(self._url("/api/reveal"), method="OPTIONS")
        with urllib.request.urlopen(req, timeout=5) as r:
            self.assertEqual(r.status, 204)
            # No Origin (a local tool): allowed, but not with a wildcard.
            self.assertEqual(r.headers.get("Access-Control-Allow-Origin"), "null")

    def _with_origin(self, path, origin, method="GET", payload=None):
        data = None if payload is None else json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(self._url(path), data=data, method=method,
                                     headers={"Origin": origin,
                                              "Content-Type": "text/plain;charset=UTF-8"})
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8"), dict(e.headers)

    def test_file_page_origin_is_allowed(self):
        status, body, headers = self._with_origin("/api/status", "null")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "null")
        self.assertEqual(json.loads(body)["app"], "music-explorer")

    def test_a_website_origin_cannot_read_or_drive_the_server(self):
        status, body, headers = self._with_origin("/api/status", "https://example.com")
        self.assertEqual(status, 403)
        self.assertIsNone(headers.get("Access-Control-Allow-Origin"))
        status, body, _ = self._with_origin("/api/exit", "https://example.com",
                                            method="POST", payload={})
        self.assertEqual(status, 403)
        self.assertFalse(self.cfg.exit.is_set())

    def test_default_port_range_is_predictable(self):
        self.assertEqual(S._port_candidates(8765), list(range(8765, 8775)))
        self.assertEqual(S._port_candidates()[0], 8765)

    def test_sources_lists_the_library_root(self):
        with self._get("/api/sources") as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertEqual(data["music_dir"], str(self.music))
        self.assertEqual(data["folders"], [])
        self.assertEqual(data["unavailable_roots"], [])

    def test_sources_keeps_missing_extra_paths_for_ui(self):
        missing = self.base / "missing extra"
        S.X.write_env_key(S.X.EXTRA_KEY, str(missing), env_path=self.cfg.env_path)
        self.addCleanup(S.X.write_env_key, S.X.EXTRA_KEY, "", env_path=self.cfg.env_path)
        with self._get("/api/sources") as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertEqual(data["folders"], [str(missing)])
        self.assertEqual(data["unavailable_roots"], [str(missing)])
        self.assertTrue(data["scan_roots_available"])

    def test_edit_source_replaces_a_missing_extra_folder_and_scans(self):
        missing = self.base / "missing extra"
        replacement = self.base / "replacement"
        replacement.mkdir()
        S.X.write_env_key(S.X.EXTRA_KEY, str(missing), env_path=self.cfg.env_path)
        self.addCleanup(S.X.write_env_key, S.X.EXTRA_KEY, "", env_path=self.cfg.env_path)
        self.pick.append(str(replacement))
        status, body, _ = self._post("/api/edit-source", {"path": str(missing)})
        result = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(result["ok"])
        self.assertTrue(result["scanning"])
        self.assertEqual(self.cfg.configured_sources(), [str(replacement)])

    def test_add_source_registers_the_folder_and_scans(self):
        extra = self.base / "extra"
        extra.mkdir(exist_ok=True)
        before = len(self.scans)
        self.pick.append(str(extra))
        status, body, _ = self._post("/api/add-source", {})
        body = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(key(body["folder"]), key(extra))
        self.assertEqual(len(self.scans), before + 1)
        saved = S.X.load_extra_sources(path=self.cfg.env_path, quiet=True)
        self.assertEqual([key(p) for p in saved], [key(extra)])
        self.assertIn("EXTRA_MUSIC_DIRS=", self.cfg.env_path.read_text(encoding="utf-8"))
        with self._get("/api/sources") as r:
            listed = json.loads(r.read().decode("utf-8"))["folders"]
        self.assertEqual([key(p) for p in listed], [key(extra)])
        # clean up so later tests see just the library
        self.cfg.state = "idle"
        self._post("/api/remove-source", {"path": str(extra)})

    def test_add_source_cancel_changes_nothing(self):
        before = len(self.scans)
        self.pick.append("")
        status, body, _ = self._post("/api/add-source", {})
        body = json.loads(body)
        self.assertEqual(status, 200)
        self.assertTrue(body["cancelled"])
        self.assertEqual(len(self.scans), before)
        listed = S.X.load_extra_sources(path=self.cfg.env_path)
        self.assertNotIn(str(self.music), listed)

    def test_add_source_refuses_a_folder_inside_the_library(self):
        self.pick.append(str(self.music))
        status, body, _ = self._post("/api/add-source", {})
        self.assertEqual(status, 400)
        self.assertIn("already inside the library", json.loads(body)["error"])

    def test_add_source_refuses_overlapping_folders(self):
        extra = self.base / "overlap"
        (extra / "Sub").mkdir(parents=True, exist_ok=True)
        self.pick.append(str(extra))
        self.assertEqual(self._post("/api/add-source", {})[0], 200)
        self.pick.append(str(extra / "Sub"))
        status, body, _ = self._post("/api/add-source", {})
        self.assertEqual(status, 400)
        self.assertIn("overlaps", json.loads(body)["error"])
        self.cfg.state = "idle"
        self._post("/api/remove-source", {"path": str(extra)})

    def test_folder_changes_do_not_interrupt_a_running_scan(self):
        old = self.base / "busy-old"
        new = self.base / "busy-new"
        old.mkdir(exist_ok=True)
        new.mkdir(exist_ok=True)
        S.X.write_env_key(S.X.EXTRA_KEY, str(old), env_path=self.cfg.env_path)
        self.addCleanup(S.X.write_env_key, S.X.EXTRA_KEY, "", env_path=self.cfg.env_path)
        before_env = self.cfg.env_path.read_bytes()
        before_root = self.cfg.music_dir
        before_scans = len(self.scans)
        for route, payload, picker in (
            ("/api/add-source", {}, str(new)),
            ("/api/edit-source", {"path": str(old)}, str(new)),
            ("/api/set-library", {}, str(new)),
            ("/api/remove-source", {"path": str(old)}, None),
        ):
            with self.subTest(route=route):
                self.cfg.state = "scanning"
                if picker:
                    self.pick.append(picker)
                status, body, _ = self._post(route, payload)
                self.assertEqual(status, 409, body)
                self.assertEqual(self.cfg.state, "scanning")
                self.assertEqual(self.cfg.env_path.read_bytes(), before_env)
                self.assertEqual(self.cfg.music_dir, before_root)
                self.assertEqual(len(self.scans), before_scans)

    def test_remove_source_forgets_it_and_scans(self):
        extra = self.base / "extra2"
        extra.mkdir(exist_ok=True)
        S.X.save_extra_sources([str(extra)], path=self.cfg.env_path)
        before = len(self.scans)
        status, body, _ = self._post("/api/remove-source", {"path": str(extra)})
        self.assertEqual(status, 200)
        self.assertEqual(len(self.scans), before + 1)
        self.assertEqual(S.X.load_extra_sources(path=self.cfg.env_path), [])

    def test_reveal_allows_a_registered_extra_root(self):
        extra = self.base / "extra3"
        extra.mkdir(exist_ok=True)
        track = extra / "bonus.mp3"
        track.write_bytes(b"audio")
        S.X.save_extra_sources([str(extra)], path=self.cfg.env_path)
        self.cfg.allowed = self.cfg.allowed | {key(track)}
        opened = []
        self.cfg.opener = opened.append
        status, _, _ = self._post("/api/reveal", {"path": str(track)})
        self.assertEqual(status, 200)
        self.assertEqual([key(p) for p in opened], [key(track)])
        self.cfg.opener = self.opened.append
        self.cfg.allowed = self.cfg.allowed - {key(track)}
        S.X.save_extra_sources([], path=self.cfg.env_path)

    # ---- stopping a scan ----
    def test_stop_without_a_scan_reports_not_running(self):
        self.cfg.state = "idle"
        status, body, _ = self._post("/api/stop", {})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["ok"])

    def test_stop_terminates_the_scan_process(self):
        srv, cfg = S.build_server(0, idle_seconds=0)
        self.addCleanup(srv.server_close)   # never served: no shutdown

        class Child:
            terminated = False

            def terminate(self):
                self.terminated = True

        child = Child()
        cfg.proc, cfg.state = child, "scanning"
        try:
            self.assertTrue(cfg.stop_scan())
            self.assertTrue(child.terminated)
            self.assertTrue(cfg.stopped)
            cfg.state = "idle"
            self.assertFalse(cfg.stop_scan())     # nothing left to stop
        finally:
            cfg.proc = None
            cfg.exit.set()

    def test_start_scan_clears_the_previous_summary(self):
        srv, cfg = S.build_server(0, idle_seconds=0)
        self.addCleanup(srv.server_close)
        cfg.refresh = lambda: None
        cfg.music_dir = str(self.base)
        cfg.fingerprint = lambda: (2, 0)
        cfg.tagger_cmd = None
        cfg.scan_cmd = [sys.executable, "-c", "print('Library: unchanged (3 tracks)')"]
        cfg.summary = "scan stopped"
        self.assertTrue(cfg.start_scan())
        self.assertEqual(cfg.summary, "")
        wait_idle(self, cfg)
        self.assertEqual(cfg.summary, "Library: unchanged (3 tracks)")

    # ---- changing the library ----
    def test_set_library_starts_the_picker_at_the_current_folder(self):
        before = self.cfg.env_path.read_text(encoding="utf-8") \
            if self.cfg.env_path.exists() else None
        self.pick.append("")
        status, body, _ = self._post("/api/set-library", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["cancelled"])
        self.assertEqual(key(self.pick_calls[-1][0]), key(self.music))
        self.assertEqual(self.cfg.music_dir, str(self.music))
        after = self.cfg.env_path.read_text(encoding="utf-8") \
            if self.cfg.env_path.exists() else None
        self.assertEqual(after, before)   # cancelling writes nothing

    def test_set_library_writes_env_and_rescans(self):
        new = self.base / "second library"
        new.mkdir(exist_ok=True)
        old, before = self.cfg.music_dir, len(self.scans)
        self.pick.append(str(new))
        try:
            status, body, _ = self._post("/api/set-library", {})
            body = json.loads(body)
            self.assertEqual(status, 200)
            self.assertEqual(key(body["folder"]), key(new))
            self.assertEqual(key(self.cfg.music_dir), key(new))
            self.assertEqual(len(self.scans), before + 1)
            lines = self.cfg.env_path.read_text(encoding="utf-8").splitlines()
            self.assertEqual([ln for ln in lines if ln.startswith("MUSIC_DIR=")],
                             [f"MUSIC_DIR={new.resolve()}"])
        finally:
            self.cfg.music_dir = old
            self.cfg.state = "idle"
            self.cfg.stopped = False
            self.cfg.env_path.write_text(f"MUSIC_DIR={old}\n", encoding="utf-8")

    def test_set_library_refuses_a_folder_around_an_extra(self):
        extra = self.base / "kept extra"
        extra.mkdir(exist_ok=True)
        S.X.save_extra_sources([str(extra)], path=self.cfg.env_path)
        old = self.cfg.music_dir
        before = self.cfg.env_path.read_text(encoding="utf-8") \
            if self.cfg.env_path.exists() else None
        self.pick.append(str(self.base))     # contains the extra folder
        try:
            status, body, _ = self._post("/api/set-library", {})
            self.assertEqual(status, 400)
            self.assertIn("overlaps", json.loads(body)["error"])
            self.assertEqual(self.cfg.music_dir, old)
            after = self.cfg.env_path.read_text(encoding="utf-8") \
                if self.cfg.env_path.exists() else None
            self.assertEqual(after, before)   # a refusal writes nothing
        finally:
            # a 400 must not register anything: the extra list is untouched
            self.assertEqual([key(p) for p in
                              S.X.load_extra_sources(path=self.cfg.env_path)],
                             [key(extra)])
            S.X.save_extra_sources([], path=self.cfg.env_path)
            self.cfg.music_dir = old

    def test_status_carries_sources_and_timestamp(self):
        with self._get("/api/status") as r:
            data = json.loads(r.read().decode("utf-8"))
        self.assertIn("folders", data)
        self.assertIn("music_dir", data)
        self.assertIn("scanned_at", data)
        self.assertIn("map_built_at", data)
        self.assertIsInstance(data["update_requires_rebuild"], bool)

    def test_startup_does_not_scan_by_default(self):
        import inspect
        self.assertFalse(inspect.signature(S.run).parameters["autoscan"].default)

    def test_map_url_carries_the_server_address(self):
        page = Path(r"C:\maps\explorer.html")
        self.assertEqual(launcher.map_url(page), page.as_uri())
        url = launcher.map_url(page, "http://127.0.0.1:8123")
        self.assertIn("?api=http%3A%2F%2F127.0.0.1%3A8123", url)
        self.assertTrue(url.startswith(page.as_uri()))

    def test_launcher_finds_existing_app_among_ports(self):
        from unittest.mock import patch

        class Response:
            def __init__(self, app):
                self.app = app

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({"app": self.app}).encode("utf-8")

        def response_for(url, timeout):
            port = int(url.split(":")[2].split("/")[0])
            return Response("music-explorer" if port == 8767 else "other")

        with patch.object(launcher.urllib.request, "urlopen", side_effect=response_for) as opener:
            self.assertEqual(launcher.find_active_session([8765, 8766, 8767]), 8767)
        self.assertEqual(opener.call_count, 3)

    def test_exit_sets_the_flag(self):
        self.addCleanup(self.cfg.exit.clear)
        status, _, _ = self._post("/api/exit", {})
        self.assertEqual(status, 200)
        self.assertTrue(self.cfg.exit.is_set())
        self.assertEqual(self._post("/api/scan", {})[0], 503)

    def test_exit_waits_for_active_work(self):
        for state, stage in [("scanning", "import"), ("idle", "scan")]:
            with self.subTest(state=state, stage=stage), \
                    mock.patch.multiple(self.cfg, state=state, stage=stage):
                self.assertEqual(self._post("/api/exit", {})[0], 409)
                self.assertFalse(self.cfg.exit.is_set())

    def test_exit_waits_for_a_pending_folder_picker(self):
        entered, release = threading.Event(), threading.Event()
        def picker(*args):
            entered.set()
            release.wait(5)
            return ""

        # A picker may remain open while the server reports an idle map.
        with mock.patch.object(self.cfg, "picker", picker):
            with ThreadPoolExecutor(1) as pool:
                pending = pool.submit(self._post, "/api/add-source", {})
                try:
                    self.assertTrue(entered.wait(5))
                    self.assertEqual(self._post("/api/exit", {})[0], 409)
                    self.assertFalse(self.cfg.exit.is_set())
                finally:
                    release.set()
                self.assertEqual(pending.result()[0], 200)

    def test_session_probe_does_not_check_library_drift(self):
        with mock.patch.object(self.cfg, "changed", side_effect=AssertionError), \
                mock.patch.object(self.cfg, "mapped_tracks_missing_tags", side_effect=AssertionError):
            with self._get("/api/status?session=1") as response:
                self.assertEqual(json.load(response), {"app": S.APP_ID, "state": "idle", "stage": ""})


class TestLauncher(unittest.TestCase):
    def test_launch_refreshes_stale_shell_without_rebuilding_or_changing_payload(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            page = base / "explorer.html"
            template = base / "template.html"
            payload = r'{"tracks": [{"x": 0.5000, "y": -0.25, "name": "<\/script>"}]}'
            page.write_text(f"<old>const DATA = {payload};</old>", encoding="utf-8")
            template.write_text("<new>const DATA = __DATA__;</new>", encoding="utf-8")
            os.utime(page, (1, 1))
            with mock.patch.multiple(S.X, OUT_HTML=page, TEMPLATE=template,
                                     MUSIC_DIR="", load_settings=mock.DEFAULT), \
                 mock.patch.object(launcher, "prepare_user_data") as prepare, \
                 mock.patch.object(launcher, "find_active_session", return_value=None), \
                 mock.patch.object(S.X, "write_html") as build, \
                 mock.patch.object(S, "run") as run:
                launcher.main()
                self.assertFalse(S.X.refresh_map_shell())
            prepare.assert_called_once_with(launcher.BASE_DIR)
            build.assert_not_called()
            self.assertFalse(run.call_args.kwargs["autoscan"])
            self.assertEqual(page.read_text(encoding="utf-8"), f"<new>const DATA = {payload};</new>")


class TestPortBinding(unittest.TestCase):
    """The map discovers the server by port, so binding must be exclusive."""

    def bind(self, first):
        (srv, cfg), trouble = S.bind_server(first=first, idle_seconds=0)
        self.addCleanup(srv.server_close)   # never ran serve_forever: no shutdown
        cfg.exit.set()
        return srv, cfg, trouble

    def test_first_free_port_is_taken_then_the_next_one(self):
        first = 18765
        srv1, cfg1, trouble1 = self.bind(first)
        self.assertEqual(trouble1, "")
        self.assertEqual(cfg1.port, first)
        _, cfg2, _ = self.bind(first)
        self.assertEqual(cfg2.port, first + 1)
        self.assertNotEqual(cfg1.port, cfg2.port)

    def test_a_busy_range_falls_back_to_a_random_port(self):
        first = 18865
        held = []
        for _ in range(10):
            (srv, cfg), _ = S.bind_server(first=first, idle_seconds=0)
            held.append(srv)
            cfg.exit.set()
        self.addCleanup(lambda: [s.server_close() for s in held])
        (srv, cfg), trouble = S.bind_server(first=first, idle_seconds=0)
        self.addCleanup(srv.server_close)
        cfg.exit.set()
        self.assertTrue(trouble)                          # tells the user why
        self.assertNotIn(cfg.port, S._port_candidates(first))


class TestScanPipeline(unittest.TestCase):
    """A Scan runs the Essentia tagger, then the CLAP map - both stoppable.

    Real subprocesses (tiny python one-liners), so this covers the actual spawn,
    the pipe reader and the stage hand-off rather than a mock of them.
    """

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="clap_scan_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.marker = self.base / "order.txt"
        srv, cfg = S.build_server(0, idle_seconds=0)
        self.addCleanup(srv.server_close)
        cfg.refresh = lambda: None       # no CSV to re-read in a temp world
        self.cfg = cfg
        self.cfg.csv_path = self.base / "map.csv"
        self.music = self.base / "music"
        self.music.mkdir()
        (self.music / "a.mp3").write_bytes(b"a")
        (self.music / "b.mp3").write_bytes(b"b")
        self.cfg.music_dir = str(self.music)
        self.cfg.sources = lambda: []

    def step(self, mark, rc=0, line=""):
        code = (f"open(r'{self.marker}', 'a').write({mark!r}); "
                f"print({line!r}); raise SystemExit({rc})")
        return [sys.executable, "-c", code]

    def test_scan_filters_only_exact_mpg123_comment_diagnostic(self):
        diagnostic = (r"[C:\vcpkg\buildtrees\mpg123\src\-66150af195.clean\src"
                      r"\libmpg123\id3.c:process_comment():587] error: "
                      "No comment text / valid description?")
        variant = (r"[D:\build\mpg123\src\release\src\libmpg123\id3.c:"
                   "process_comment():42] error: No comment text / valid description?")
        retained = [
            diagnostic + " extra",
            "prefix " + diagnostic,
            diagnostic.replace("mpg123\\src", "other\\src"),
            diagnostic.replace("process_comment()", "process_frame()"),
            diagnostic.replace("valid description?", "invalid description?"),
            "ERROR: genuine failure",
        ]
        output = [diagnostic, variant] + retained
        code = f"import sys; print({chr(10).join(output)!r}); sys.exit(3)"
        self.cfg.scan_cmd = [sys.executable, "-c", code]
        self.cfg.tagger_cmd = self.step("t")
        with mock.patch("builtins.print") as terminal, \
             mock.patch("app.core.library_groups.store"):
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        printed = [call.args[0] for call in terminal.call_args_list if call.args]
        for line in (diagnostic, variant):
            self.assertNotIn(line, self.cfg.log)
            self.assertNotIn(line, printed)
        for line in retained:
            # The worker historically strips output before logging and printing.
            self.assertIn(line.strip(), self.cfg.log)
            self.assertIn(line.strip(), printed)
        self.assertEqual(self.cfg.state, "error")
        self.assertEqual(self.cfg.error, "ERROR: genuine failure")

    def write_tags(self, path, *, partial=False, omit=()):
        evidence = {}
        for file in self.music.glob("*.mp3"):
            if file.name not in omit:
                stat = file.stat()
                evidence[file.name] = {"size": stat.st_size, "mtime": stat.st_mtime}
        path.write_text(json.dumps({"meta": {"partial": partial}, "tracks": evidence}),
                        encoding="utf-8")

    def order(self):
        return self.marker.read_text(encoding="utf-8") if self.marker.exists() else ""

    def unchanged_map_fixture(self):
        data = self.base / "data"
        data.mkdir()
        csv_path = self.base / "clap_ranked.csv"
        html_path = self.base / "explorer.html"
        template = self.base / "template.html"
        env_path = self.base / ".env"
        tags_path = data / "essentia_tags.json"
        template.write_text("template", encoding="utf-8")
        env_path.write_text("MUSIC_DIR=fixture\n", encoding="utf-8")
        paths = S.X.scan_sources(roots=[(str(self.music), "library")])
        cache = {}
        for path in paths:
            size, mtime = S.X.inspect(path)
            cache[path] = (mtime, size, b"embedding")
        csv_path.write_text("path\n" + "\n".join(paths) + "\n", encoding="utf-8")
        html_path.write_text("existing map", encoding="utf-8")
        built = time.time_ns() + 10_000_000_000
        os.utime(csv_path, ns=(built, built))
        os.utime(html_path, ns=(built, built))
        self.cfg.env_path = env_path
        self.cfg.csv_path = csv_path
        return {
            "OUT_CSV": csv_path,
            "OUT_HTML": html_path,
            "TEMPLATE": template,
            "ENV_PATH": env_path,
            "TAGS_JSON": tags_path,
            "DATA_DIR": data,
        }, cache

    def test_unchanged_library_skips_tagger_and_map_build(self):
        for i in range(3):
            (self.music / f"fixture-{i}.mp3").write_bytes(b"audio")
        attrs, cache = self.unchanged_map_fixture()
        newer = time.time_ns() + 20_000_000_000
        self.write_tags(attrs["TAGS_JSON"])
        for name in ("TEMPLATE", "ENV_PATH", "TAGS_JSON"):
            os.utime(attrs[name], ns=(newer, newer))
        outputs = [attrs["OUT_CSV"], attrs["OUT_HTML"]]
        before = [(path.read_bytes(), path.stat().st_mtime_ns) for path in outputs]
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache):
            self.assertTrue(self.cfg.start_scan())
        self.assertEqual(self.order(), "")
        self.assertEqual(self.cfg.state, "idle")
        self.assertTrue(self.cfg.scan_unchanged)
        self.assertEqual(self.cfg.summary, "Library: unchanged (5 tracks)")
        self.assertEqual(self.cfg.scanned_at, 0.0)
        self.assertEqual(
            [(path.read_bytes(), path.stat().st_mtime_ns) for path in outputs], before)
        self.write_tags(attrs["TAGS_JSON"], partial=True)
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache):
            self.assertTrue(self.cfg.start_scan())
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertFalse(self.cfg.scan_unchanged)

    def test_new_track_prevents_unchanged_scan_skip(self):
        attrs, cache = self.unchanged_map_fixture()
        (self.music / "c.mp3").write_bytes(b"c")
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache):
            self.assertTrue(self.cfg.start_scan())
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertFalse(self.cfg.scan_unchanged)

    def test_removed_track_prevents_unchanged_scan_skip(self):
        (self.music / "c.mp3").write_bytes(b"c")
        attrs, cache = self.unchanged_map_fixture()
        self.write_tags(attrs["TAGS_JSON"])
        (self.music / "c.mp3").unlink()
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache):
            self.assertTrue(self.cfg.start_scan())
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "m")
        self.assertFalse(self.cfg.scan_unchanged)

    def test_modified_track_prevents_unchanged_scan_skip(self):
        attrs, cache = self.unchanged_map_fixture()
        (self.music / "a.mp3").write_bytes(b"changed")
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache):
            self.assertTrue(self.cfg.start_scan())
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertFalse(self.cfg.scan_unchanged)

    def test_relocated_tracks_prevent_unchanged_scan_skip(self):
        attrs, cache = self.unchanged_map_fixture()
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        relocated = self.base / "relocated"
        self.music.rename(relocated)
        self.cfg.music_dir = str(relocated)
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache):
            self.assertTrue(self.cfg.start_scan())
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertFalse(self.cfg.scan_unchanged)

    def test_scan_refuses_when_no_library_root_exists(self):
        self.cfg.music_dir = str(self.base / "missing")
        self.assertFalse(self.cfg.start_scan())
        self.assertEqual(self.cfg.state, "error")
        self.assertIn("Use Edit", self.cfg.error)
        self.assertEqual(self.order(), "")

    def test_scan_refuses_when_library_has_fewer_than_two_audio_files(self):
        empty = self.base / "empty"
        empty.mkdir()
        self.cfg.music_dir = str(empty)
        self.assertFalse(self.cfg.start_scan())
        self.assertEqual(self.cfg.state, "error")
        self.assertIn("at least 2 supported audio files", self.cfg.error)
        self.assertEqual(self.order(), "")

    def test_scan_subprocess_uses_current_roots_not_stale_environment(self):
        from unittest.mock import patch
        extra = self.base / "extra"
        extra.mkdir()
        self.cfg.sources = lambda: [str(extra)]
        self.cfg.tagger_cmd = None
        self.cfg.scan_cmd = [
            sys.executable, "-c",
            "import os; print('ROOTS='+os.environ['MUSIC_DIR']+'|'+"
            "os.environ['EXTRA_MUSIC_DIRS'])",
        ]
        with patch.dict(os.environ, {"MUSIC_DIR": "stale-root",
                                     "EXTRA_MUSIC_DIRS": "stale-extra"}):
            self.assertTrue(self.cfg.start_scan())
            wait_idle(self, self.cfg)
        self.assertIn(f"ROOTS={self.music}|{extra}", self.cfg.log)

    def test_scan_tags_first_then_builds_the_map(self):
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m", line="Library: unchanged (3 tracks)")
        self.assertTrue(self.cfg.start_scan())
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertEqual(self.cfg.state, "idle")
        self.assertEqual(self.cfg.summary, "Library: unchanged (3 tracks)")
        self.assertGreater(self.cfg.scanned_at, 0)
        self.assertRegex(self.cfg.log[-1], r"^Scan Total Time: .+ seconds?$")

    def test_update_reports_total_time_without_starting_tagger(self):
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        tags = self.base / "tags.json"
        self.write_tags(tags)
        with mock.patch("app.core.library_groups.store"), \
             mock.patch.object(S.X, "TAGS_JSON", tags):
            self.assertTrue(self.cfg.start_scan(groups=[]))
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "m")
        self.assertRegex(self.cfg.log[-1], r"^Update Total Time: .+ seconds?$")

    def test_partial_tags_resume_on_update_without_library_drift(self):
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        tags = self.base / "tags.json"
        self.write_tags(tags, partial=True)
        with mock.patch("app.core.library_groups.store"), \
             mock.patch.object(S.X, "TAGS_JSON", tags):
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")

    def test_one_missing_tag_with_completed_checkpoint_triggers_incremental_update(self):
        self.cfg.tagger_cmd = self.step("t")
        code = f"open(r'{self.marker}', 'a').write('m'); print(__import__('sys').argv[1])"
        self.cfg.scan_cmd = [sys.executable, "-c", code]
        tags = self.base / "tags.json"
        self.write_tags(tags, omit={"b.mp3"})
        self.cfg.csv_path = self.base / "map.csv"
        with self.cfg.csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["path"])
            writer.writerows([[str(self.music / name)] for name in ("a.mp3", "b.mp3")])
        with mock.patch("app.core.library_groups.store"), \
             mock.patch.object(S.X, "TAGS_JSON", tags):
            self.assertEqual(self.cfg.mapped_tracks_missing_tags(), (1, 0))
            self.assertEqual(self.order(), "")
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertTrue(self.cfg.repair_rebuild)
        self.assertIn("--rebuild-layout", self.cfg.log)
        self.assertNotIn("--force", self.cfg.log)

    def test_update_with_untagged_new_track_starts_smart_rebuild(self):
        removed = self.music / "removed.mp3"
        removed.write_bytes(b"old")
        attrs, cache = self.unchanged_map_fixture()
        tags = self.base / "tags.json"
        self.write_tags(tags)
        removed.unlink()
        (self.music / "new.mp3").write_bytes(b"new")
        self.cfg.tagger_cmd = self.step("t")
        code = f"open(r'{self.marker}', 'a').write('m'); print(__import__('sys').argv[1:])"
        self.cfg.scan_cmd = [sys.executable, "-c", code]
        with mock.patch.multiple(S.X, **{**attrs, "TAGS_JSON": tags}), \
             mock.patch.object(S.X, "load_cache", return_value=cache), \
             mock.patch("app.core.library_groups.store"):
            self.assertEqual(self.cfg.mapped_tracks_missing_tags(), (1, 0))
            self.assertTrue(self.cfg.update_requires_rebuild)
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertTrue(self.cfg.repair_rebuild)
        self.assertTrue(any("--rebuild-layout" in line for line in self.cfg.log))

    def test_removal_only_updates_without_tagger_or_layout_rebuild(self):
        (self.music / "removed.mp3").write_bytes(b"remove")
        attrs, cache = self.unchanged_map_fixture()
        self.write_tags(attrs["TAGS_JSON"], partial=True, omit={"b.mp3"})
        (self.music / "removed.mp3").unlink()
        self.cfg.tagger_cmd = self.step("t")
        code = f"open(r'{self.marker}', 'a').write('m'); print(__import__('sys').argv[1:])"
        self.cfg.scan_cmd = [sys.executable, "-c", code]
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache), \
             mock.patch("app.core.library_groups.store"):
            self.assertEqual(self.cfg.mapped_tracks_missing_tags(), (1, 0))
            self.assertFalse(self.cfg.update_requires_rebuild)
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "m")
        self.assertFalse(self.cfg.repair_rebuild)
        self.assertTrue(any(line == "[]" for line in self.cfg.log))

    def test_removal_with_modified_survivor_still_tags_and_rebuilds(self):
        removed = self.music / "removed.mp3"
        removed.write_bytes(b"remove")
        attrs, cache = self.unchanged_map_fixture()
        self.write_tags(attrs["TAGS_JSON"])
        removed.unlink()
        (self.music / "a.mp3").write_bytes(b"changed")
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        with mock.patch.multiple(S.X, **attrs), \
             mock.patch.object(S.X, "load_cache", return_value=cache), \
             mock.patch("app.core.library_groups.store"):
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertTrue(self.cfg.repair_rebuild)

    def test_completed_tags_not_yet_in_map_rebuild_without_retagging(self):
        self.cfg.tagger_cmd = self.step("t")
        code = f"open(r'{self.marker}', 'a').write('m'); print(__import__('sys').argv[1])"
        self.cfg.scan_cmd = [sys.executable, "-c", code]
        tags = self.base / "tags.json"
        self.write_tags(tags)
        with self.cfg.csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(["path", "tag_source"])
            writer.writerows([[str(self.music / name), "clap"] for name in ("a.mp3", "b.mp3")])
        with mock.patch("app.core.library_groups.store"), mock.patch.object(S.X, "TAGS_JSON", tags):
            self.assertEqual(self.cfg.mapped_tracks_missing_tags(), (0, 2))
            self.assertTrue(self.cfg.start_scan(groups=[]))
            wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "m")
        self.assertIn("--rebuild-layout", self.cfg.log)
        self.assertTrue(self.cfg.repair_rebuild)

    def test_update_tags_new_files_when_library_has_changed(self):
        self.cfg.tagger_cmd = self.step("t")
        self.cfg.scan_cmd = self.step("m")
        with mock.patch("app.core.library_groups.store"):
            self.assertTrue(self.cfg.start_scan(groups=[]))
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")

    def test_full_rebuild_tags_incrementally_then_passes_layout_flag(self):
        tag_code = (f"open(r'{self.marker}', 'a').write('t'); "
                    "assert not __import__('sys').argv[1:]; print('Incremental tagging')")
        self.cfg.tagger_cmd = [sys.executable, "-c", tag_code]
        code = f"open(r'{self.marker}', 'a').write('m'); print(__import__('sys').argv[1])"
        self.cfg.scan_cmd = [sys.executable, "-c", code]
        self.assertTrue(self.cfg.start_scan(full_rebuild=True))
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertIn("Incremental tagging", self.cfg.log)
        self.assertIn("--rebuild-layout", self.cfg.log)
        self.assertRegex(self.cfg.log[-1], r"^Rebuild Total Time: .+ seconds?$")
        self.assertEqual(self.cfg.stages(full_rebuild=True, force_analysis=True),
                         [("tagger", self.cfg.tagger_cmd + ["--force"]),
                          ("scan", self.cfg.scan_cmd + ["--rebuild-all"])])

    def test_stage_progress_includes_counts_and_estimate(self):
        self.cfg.tag_share = 70
        self.cfg.begin_stage("tagger")
        self.cfg.stage_start -= 10
        self.cfg.progress_line("TAG_PROGRESS 12/40")
        self.assertEqual(self.cfg.progress["percent"],21)
        self.assertIn("12 of 40",self.cfg.progress["label"])
        self.assertGreater(self.cfg.progress["eta"],20)
        self.cfg.progress_line("TAG_PROGRESS 40/40")
        self.assertEqual(self.cfg.progress["percent"],70)
        self.cfg.begin_stage("scan")
        self.assertEqual(self.cfg.progress["percent"],70)
        self.cfg.progress_line("MAP_PROGRESS 1/4 Checking embeddings")
        self.assertEqual(self.cfg.progress["percent"],78)
        self.cfg.progress_line("MAP_PROGRESS 0/4 Late message")
        self.assertEqual(self.cfg.progress["percent"],78)

    def test_a_failed_tagger_still_builds_the_map(self):
        self.cfg.tagger_cmd = self.step("t", rc=2)
        self.cfg.scan_cmd = self.step("m")
        self.assertTrue(self.cfg.start_scan())
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "tm")
        self.assertEqual(self.cfg.state, "idle")          # not an error: CLAP covers it
        self.assertTrue(any("Essentia tagger exited 2" in ln for ln in self.cfg.log))

    def test_without_wsl_the_scan_is_clap_only(self):
        self.cfg.tagger_cmd = None
        self.cfg.scan_cmd = self.step("m")
        self.assertTrue(self.cfg.start_scan())
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "m")
        self.assertEqual(self.cfg.state, "idle")

    def test_a_failed_map_is_an_error(self):
        self.cfg.tagger_cmd = None
        for line, expected in (
            ("", "Map build failed (exit code 3). Check the terminal log."),
            ("ModuleNotFoundError: No module named 'librosa'",
             "Audio analysis could not start: No module named 'librosa'. Restart with start.bat, then retry Smart Rebuild."),
        ):
            with self.subTest(line=line):
                self.cfg.scan_cmd = self.step("m", rc=3, line=line)
                self.assertTrue(self.cfg.start_scan())
                wait_idle(self, self.cfg)
                self.assertEqual(self.cfg.state, "error")
                self.assertEqual(self.cfg.error, expected)

    def test_stage_is_visible_while_the_tagger_runs(self):
        self.cfg.tagger_cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
        self.cfg.scan_cmd = self.step("m")
        self.assertTrue(self.cfg.start_scan())
        self.assertEqual(self.cfg.stage, "tagger")
        self.assertEqual(self.cfg.state, "scanning")
        self.assertTrue(self.cfg.stop_scan())
        wait_idle(self, self.cfg)
        self.assertEqual(self.order(), "")       # the map step never started
        self.assertEqual(self.cfg.summary, "scan stopped")

    def test_a_second_scan_cannot_start_mid_scan(self):
        self.cfg.tagger_cmd = None
        self.cfg.scan_cmd = [sys.executable, "-c", "import time; time.sleep(10)"]
        self.assertTrue(self.cfg.start_scan())
        self.assertFalse(self.cfg.start_scan())
        self.assertTrue(self.cfg.stop_scan())
        wait_idle(self, self.cfg)


class TestDrift(unittest.TestCase):
    """The "changes have been detected" hint: advisory, cheap, never a scan."""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="clap_drift_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.music = self.base / "music"
        (self.music / "Album").mkdir(parents=True)
        self.track = self.music / "Album" / "a.mp3"
        self.track.write_bytes(b"a")
        srv, cfg = S.build_server(0, idle_seconds=0)
        self.addCleanup(srv.server_close)
        cfg.music_dir = str(self.music)
        cfg.env_path = self.base / ".env"
        cfg.csv_path = self.base / "clap_ranked.csv"
        cfg.DRIFT_TTL = 0.0
        cfg.refresh = lambda: None
        self.cfg = cfg

    def write_csv(self, rows):
        lines = ["separator,path"] + [f"a,{self.track}" for _ in range(rows)]
        self.cfg.csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def test_no_csv_means_no_hint(self):
        self.assertFalse(self.cfg.changed())

    def test_same_library_is_not_a_change(self):
        self.write_csv(1)
        os.utime(self.track, (time.time() - 60, time.time() - 60))
        self.assertFalse(self.cfg.changed())

    def test_a_new_file_is_a_change(self):
        self.write_csv(1)
        (self.music / "Album" / "b.mp3").write_bytes(b"b")
        self.assertTrue(self.cfg.changed())

    def test_replacing_a_path_with_an_older_file_is_a_change(self):
        self.write_csv(1)
        replacement = self.track.with_name("replacement.mp3")
        self.track.rename(replacement)
        older = time.time() - 60
        os.utime(replacement, (older, older))
        self.assertTrue(self.cfg.changed())

    def test_a_touched_file_is_a_change(self):
        self.write_csv(1)
        later = time.time() + 30
        os.utime(self.track, (later, later))
        self.assertTrue(self.cfg.changed())

    def test_a_removed_file_is_a_change(self):
        self.write_csv(2)
        self.assertTrue(self.cfg.changed())

    def test_non_audio_files_are_not_counted(self):
        self.write_csv(1)
        (self.music / "Album" / "cover.jpg").write_bytes(b"x")
        os.utime(self.track, (time.time() - 60, time.time() - 60))
        self.assertFalse(self.cfg.changed())

    def test_the_verdict_is_cached_between_polls(self):
        self.write_csv(1)
        self.assertFalse(self.cfg.changed())
        self.cfg.DRIFT_TTL = 60.0
        (self.music / "Album" / "b.mp3").write_bytes(b"b")
        self.assertFalse(self.cfg.changed())      # still the cached answer
        self.cfg.DRIFT_TTL = 0.0
        self.assertTrue(self.cfg.changed())

    def test_a_running_scan_is_not_a_change(self):
        self.write_csv(1)
        (self.music / "Album" / "b.mp3").write_bytes(b"b")
        self.cfg.state = "scanning"
        self.assertFalse(self.cfg.changed())


class TestTaggerCommand(unittest.TestCase):
    def test_windows_paths_become_wsl_mounts(self):
        self.assertEqual(S.wsl_path(r"D:\Projects_Lexar\clap-sorter"),
                         "/mnt/d/Projects_Lexar/clap-sorter")
        self.assertEqual(S.wsl_path("/home/me/repo"), "/home/me/repo")

    def test_the_command_runs_the_tagger_from_the_repo(self):
        with mock.patch.object(S.shutil, "which", return_value=r"C:\wsl.exe"), \
             mock.patch.object(S, "BASE_DIR", r"D:\my projects\map's app"), \
             mock.patch.object(S.X, "USER_DATA", r"C:\Sogravis Map\user_data"):
            cmd = S.tagger_command()
        self.assertIsNotNone(cmd)
        self.assertEqual(cmd[0], r"C:\wsl.exe")
        self.assertIn("-m app.analysis.tagger.tag_essentia", cmd[-1])
        self.assertIn("~/.venvs/essentia/bin/python", cmd[-1])
        self.assertTrue(cmd[-1].startswith("""cd '/mnt/d/my projects/map'"'"'s app' &&"""))
        self.assertTrue(cmd[-1].endswith("--user-data '/mnt/c/Sogravis Map/user_data'"))

    def test_no_wsl_means_no_command(self):
        with mock.patch.object(S.shutil, "which", return_value=None):
            self.assertIsNone(S.tagger_command())


if __name__ == "__main__":
    unittest.main()
