"""Isolated strict full-release runtime checks; no WSL or audio processing."""
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from app.backend import server
from app.core import explorer as X


class FullInstallerRuntimeTests(unittest.TestCase):
    def test_manifest_opt_in_only_for_frozen_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            exe = str(Path(tmp) / "Sogravis.exe")
            manifest = Path(tmp) / "release-manifest.json"
            with mock.patch.object(X.sys, "executable", exe), mock.patch.object(
                    X.sys, "frozen", True, create=True):
                self.assertFalse(X.essentia_required())
                for value, expected in [(True, True), (False, False), ("true", False)]:
                    manifest.write_text(json.dumps({"essentia_required": value}), encoding="utf-8")
                    self.assertEqual(X.essentia_required(), expected)
                with mock.patch.object(X.sys, "frozen", False):
                    self.assertFalse(X.essentia_required())

    def test_evidence_must_be_current_and_complete(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(X, "MUSIC_DIR", tmp):
            path = Path(tmp) / "fixture.wav"
            path.write_bytes(b"fixture")
            size, stamp = X.inspect(str(path))
            evidence = {X.evidence_key(str(path), tmp): {"size": size, "mtime": stamp / 1e9}}
            X.require_essentia_evidence([str(path)], evidence, {})
            for records, meta in [({}, {}), (evidence, {"partial": True}),
                                  ({next(iter(evidence)): {"size": 0, "mtime": 0}}, {})]:
                with self.assertRaisesRegex(SystemExit, "Finish Sogravis Map Setup"):
                    X.require_essentia_evidence([str(path)], records, meta)

    def test_tagger_failure_does_not_start_map(self):
        cfg = server.Config(0, allowed=set(), tagger_cmd=["tagger"])
        cfg.proc = mock.Mock(stdout=io.StringIO("tagger failed\n"))
        cfg.proc.wait.return_value = 1
        cfg.state = "scanning"
        cfg.stage_start = 0
        with mock.patch.object(X, "essentia_required", return_value=True), mock.patch.object(
                cfg, "_next_stage") as next_stage:
            cfg._scan_worker([("tagger", ["tagger"]), ("scan", ["scan"])], "Scan", 0)
        self.assertEqual(cfg.state, "error")
        self.assertIn("Finish Sogravis Map Setup", cfg.error)
        next_stage.assert_not_called()

    def test_development_scan_does_not_rediscover_tagger(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(
                server, "tagger_command", return_value=None) as discover:
            cfg = server.Config(0, allowed=set(), music_dir=tmp, scan_cmd=["fixture-scan"])
            cfg.tagger_cmd = ["fixture-tagger"]
            discover.reset_mock()
            with mock.patch.object(X, "essentia_required", return_value=False), \
                    mock.patch.object(X, "scan_sources", return_value=["one", "two"]), \
                    mock.patch.object(cfg, "sources", return_value=[]), \
                    mock.patch.object(cfg, "_spawn") as spawn, \
                    mock.patch.object(server.threading, "Thread"):
                self.assertTrue(cfg.start_scan(full_rebuild=True))
            discover.assert_not_called()
            spawn.assert_called_once_with(["fixture-tagger"])


if __name__ == "__main__":
    unittest.main()
