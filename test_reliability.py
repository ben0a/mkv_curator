import contextlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import mkv_curator as app


class BatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "film.mkv"
        self.src.touch()
        self.dst = self.src.with_suffix(".m4v")
        self.state = app.state_file(self.root)
        self.meta = {"streams": [{"codec_type": "video", "index": 0, "codec_name": "h264"}]}

    def cli(self, *args):
        argv = ["mkv_curator", "--config", str(self.root / "empty.toml"), "--input", str(self.src),
                "--ffmpeg-bin", sys.executable, "--ffprobe-bin", sys.executable, *args]
        with patch.object(sys, "argv", argv), patch.object(app, "ffprobe_json", return_value=self.meta), \
                patch.object(app.signal, "signal"), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(out):
            rc = app.main()
            self.output = out.getvalue()
            return rc

    def test_resume_only_replaces_known_incomplete_output(self):
        self.dst.write_bytes(b"keep")
        for status in ("done", "skipped_exists", "failed", "paused", "running", "interrupted"):
            app.update_file_state(self.state, self.src, self.dst, status)
            previous = app.read_state(self.state)["files"]
            self.assertTrue(app.skip_existing(self.src, self.dst, False, previous))
            self.assertEqual(app.skip_existing(self.src, self.dst, True, previous),
                             status in ("done", "skipped_exists"))
            previous[str(self.src)]["dst"] = "elsewhere"
            self.assertTrue(app.skip_existing(self.src, self.dst, True, previous))
        for corrupt in ("{", "[]", '{"files":{"bad":null}}'):
            self.state.write_text(corrupt)
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertTrue(app.skip_existing(self.src, self.dst, True, app.read_state(self.state)["files"]))
        self.dst.unlink()
        self.assertFalse(app.skip_existing(self.src, self.dst, True, {str(self.src): {"status": "done"}}))

    def test_both_interfaces_protect_done_and_unknown_outputs(self):
        self.dst.write_bytes(b"good")
        with patch.object(app, "convert_one") as convert:
            for mode in ([], ["--plain"]):
                self.assertEqual(self.cli(*mode, "--resume"), 0)
                app.update_file_state(self.state, self.src, self.dst, "done")
                self.assertEqual(self.cli(*mode), 0)
                self.assertEqual(self.cli(*mode, "--resume"), 0)
                self.assertEqual(app.read_state(self.state)["files"][str(self.src)]["status"], "done")
                self.state.unlink()
            convert.assert_not_called()

    def test_dry_runs_are_read_only(self):
        self.dst.write_bytes(b"keep")
        for name in ("mkv_curator_report.json", "mkv_curator_report.jsonl"):
            (self.root / name).write_bytes(b"keep")
        app.update_file_state(self.state, self.src, self.dst, "done")
        def snapshot():
            return {p: (p.stat().st_mtime_ns, p.read_bytes()) for p in self.root.iterdir()}
        before = snapshot()
        for mode in ([], ["--plain"]):
            self.assertEqual(self.cli(*mode, "--dry-run"), 0)
            self.assertEqual(self.cli(*mode, "--dry-run", "--output-dir", str(self.root / "new")), 0)
            self.assertEqual(snapshot(), before)

    def test_policy_skips_and_probe_failures(self):
        self.meta["streams"][0].update(pix_fmt="yuv420p10le", side_data_list=[
            {"side_data_type": "DOVI configuration record", "dv_profile": 5, "dv_bl_signal_compatibility_id": 0}])
        for mode in ([], ["--plain"]):
            for dry in ([], ["--dry-run"]):
                self.assertEqual(self.cli(*mode, *dry, "--dovi-policy", "skip"), 0, self.output)
                self.assertIn("SKIP", self.output.upper())
        self.meta = {"streams": []}
        for mode in ([], ["--plain"]):
            self.assertEqual(self.cli(*mode, "--dry-run"), 1)
