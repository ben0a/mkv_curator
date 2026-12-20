import contextlib
import io
import json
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

    def test_failed_validation_and_encoder_preserve_existing_output(self):
        self.dst.write_bytes(b"old media")
        app.update_file_state(self.state, self.src, self.dst, "interrupted")
        def encode(argv, *_):
            Path(argv[-1]).write_bytes(b"bad output")
            return 0, ""
        with patch.object(app, "_run_ffmpeg_command", side_effect=encode):
            self.assertEqual(self.cli("--resume"), 1)
        self.assertEqual(self.dst.read_bytes(), b"old media")
        self.assertEqual(app.read_state(self.state)["files"][str(self.src)]["failed_stage"], "validation")
        for mode in ([], ["--plain"]):
            with patch.object(app, "_run_ffmpeg_command", return_value=(17, "bad encoder")):
                self.assertEqual(self.cli("--resume", *mode), 1)
                self.assertIn("bad encoder", self.output)
            self.assertEqual(self.dst.read_bytes(), b"old media")
            self.assertFalse(list(self.root.glob(".mkv_curator-*")))
        self.dst.write_bytes(b"replacement from a different application")
        with patch.object(app, "_run_ffmpeg_command") as runner:
            self.assertEqual(self.cli("--resume"), 0)
            runner.assert_not_called()

    def test_diagnostics_are_bounded_and_drained(self):
        cmd = [sys.executable, "-c", "import sys; print('details\\n' * 40000 + 'last error', file=sys.stderr); sys.exit(7)"]
        code, tail = app._run_ffmpeg_command(cmd, app.ConversionProgress(), None)
        self.assertEqual(code, 7)
        self.assertIn("last error", tail)
        self.assertLessEqual(len(tail.splitlines()), 20)

    def test_validate_each_planned_track(self):
        plan = {"video": {}, "audio": {"fra": {"channels": 8}, "eng": {"channels": 6}},
                "subs": {"fra": [{}], "eng": []}}
        eff = {"audio_mode": "stereo_plus_multichannel"}
        video = {"codec_type": "video", "duration": "1000"}
        sub = {"codec_type": "subtitle", "codec_name": "mov_text", "tags": {"language": "fra"}}
        audio = [{"codec_type": "audio", "duration": "1000", "tags": {"language": lang}, "channels": channels}
                 for lang, channels in [("fra", 2), ("fra", 8), ("eng", 2), ("eng", 6)]]
        def validate(streams):
            return app.output_duration_error({"format": {"duration": "1000"}}, {"streams": streams}, plan, eff)
        tracks = [video, sub, *audio]
        self.assertIsNone(validate(tracks))
        for i in range(len(tracks)):
            self.assertIsNotNone(validate(tracks[:i] + tracks[i+1:]))
        self.assertIn("expected eng", validate(tracks[:-1] + [dict(audio[-1], channels=2)]))
        for duration in ["N/A", "nan", "0", "100"]:
            audio[-1]["duration"] = duration
            self.assertIn("audio duration", validate(tracks))
        plan["audio"]["eng"]["tags"] = {"DURATION": "00:01:40.000000000"}
        self.assertIsNone(validate(tracks))

    def test_language_aliases_and_vfq(self):
        for alias in ("fr", "fre", "fra", "FR", " Fre "):
            self.assertEqual(app.language_settings([alias, "fra"], "audio", "exclude"), (["fra"], "exclude"))
        self.assertEqual(self.cli("--keep-audio-langs", "fr,FRE,EN,eng,vfq", "--keep-sub-langs", "VFQ",
                                  "--print-effective-config"), 0)
        eff = json.loads(self.output)
        self.assertEqual(eff["keep_audio_langs"], ["fra", "eng"])
        self.assertEqual(eff["keep_sub_langs"], ["fra"])
        self.assertEqual(eff["sub_vfq_policy"], "prefer_non_vfq")
        self.meta["streams"].extend([
            {"index": 1, "codec_type": "audio", "tags": {"language": "spa", "title": "Original"}},
            {"index": 2, "codec_type": "audio", "tags": {"language": "fra", "title": "VFQ"}},
            {"index": 3, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "fr-ca"}},
            {"index": 4, "codec_type": "subtitle", "codec_name": "dvd_subtitle", "tags": {"language": "fr"}},
            {"index": 5, "codec_type": "subtitle", "codec_name": "subrip", "tags": {"language": "fr", "title": "SDH VFQ"}},
        ])
        plan = app.build_plan(self.meta, eff)
        self.assertIsNone(plan["audio"]["eng"])
        self.assertEqual(plan["audio"]["fra"]["index"], 2)
        self.assertEqual([s["index"] for s in plan["subs"]["fra"]], [3])
        self.meta["streams"].append({"index": 6, "codec_type": "audio", "tags": {"language": "fre"}})
        self.assertEqual(app.build_plan(self.meta, eff)["audio"]["fra"]["index"], 6)

    def test_configuration_errors_precede_writes(self):
        for flag in ("--keep-audio-langs", "--keep-sub-langs"):
            self.assertEqual(self.cli(flag, "eng,spa", "--output-dir", str(self.root / "new")), 2)
            self.assertIn("spa", self.output)
            self.assertIn("Accepted values", self.output)
        self.assertFalse((self.root / "new").exists())
        self.assertEqual(self.cli("--ffmpeg-bin", str(self.src)), 2)
        self.assertIn("not executable", self.output)
        self.assertFalse(self.state.exists())

    def test_config_and_cli_tool_precedence(self):
        cfg = self.root / "tools.toml"
        cfg.write_text('[paths]\nffmpeg_bin="custom"\nffprobe_bin="customprobe"\n')
        for args, expected in [([], "ffmpeg"), (["--config", str(cfg)], "custom"),
                               (["--config", str(cfg), "--ffmpeg-bin", "override"], "override")]:
            with patch.object(sys, "argv", ["app", "--input", str(self.src), "--print-effective-config", *args]), \
                    patch.object(app, "DEFAULT_CONFIG_PATH", self.root / "absent"), \
                    patch.object(app.signal, "signal"), contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(app.main(), 0)
                self.assertEqual(json.loads(out.getvalue())["ffmpeg_bin"], expected)

    def test_dovi_profile5_and_sdr_signaling(self):
        self.cli("--print-effective-config")
        eff = json.loads(self.output)
        for encoder in ("videotoolbox_10bit", "libx265_10bit"):
            eff["sdr_encoder"] = encoder
            args = app.build_video_args(app.build_plan(self.meta, eff), eff)
            self.assertIn("bt709", args)
            self.assertNotIn("smpte2084", args)
            self.assertNotIn("hdr10=1", " ".join(args))
        self.meta["streams"][0].update(pix_fmt="yuv420p10le", side_data_list=[
            {"side_data_type": "DOVI configuration record", "dv_profile": 5, "dv_bl_signal_compatibility_id": 0}])
        plan = app.build_plan(self.meta, eff)
        self.assertTrue(app.build_video_filter_args(plan)[1].startswith(app.DOVI_PROFILE5_FILTER + ","))
        self.assertIn("smpte2084", app.build_video_args(plan, eff))
