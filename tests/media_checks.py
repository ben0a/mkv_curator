"""Opt-in macOS tests. All media and configuration stay in a temporary directory."""

import contextlib
import hashlib
import io
import json
import os
import secrets
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import mkv_curator as app


def ffmpeg(*args):
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-xerror", *args], check=True, timeout=90)


class MediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "sample.mkv"
        self.dst = self.src.with_suffix(".m4v")
        self.config = self.root / "config.toml"
        self.config.write_text('[video]\nx265_preset="medium"\n')
        self.cmd = [sys.executable, "-B", app.__file__, "--input", str(self.src), "--config", str(self.config)]

    def run_app(self, *args):
        result = subprocess.run([*self.cmd, *args], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        ffmpeg("-i", self.dst, "-map", "0:v", "-map", "0:a?", "-f", "null", "-")
        return app.ffprobe_json("ffprobe", self.dst)["streams"]

    def test_sparse_subtitles_and_short_secondary_audio(self):
        sub = self.root / "forced.srt"
        sub.write_text("1\n00:00:01,000 --> 00:00:02,000\nFirst\n\n"
                       "2\n00:01:35,000 --> 00:01:36,000\nLast\n")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=320x240:r=5:d=100",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1:d=100",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=7.1:d=100", "-i", sub,
               "-map", "0", "-map", "1", "-map", "2", "-map", "3",
               "-metadata:s:a:0", "language=fra", "-metadata:s:a:1", "language=eng",
               "-metadata:s:s:0", "language=fra", "-disposition:s:0", "forced",
               "-c:v", "ffv1", "-c:a", "aac", "-c:s", "srt", self.src)
        streams = self.run_app()
        tracks = [s for s in streams if s["codec_type"] == "audio"]
        self.assertEqual([(s["tags"]["language"], s["channels"]) for s in tracks],
                         [("fra", 2), ("fra", 6), ("eng", 2), ("eng", 8)])
        self.assertTrue(all(abs(float(s["duration"]) - 100) < 1 for s in tracks))
        self.assertEqual([s["disposition"]["default"] for s in tracks], [1, 0, 0, 0])
        self.assertEqual(streams[-1]["codec_name"], "mov_text")
        self.assertTrue(streams[-1]["disposition"]["forced"])

        short = self.root / "truncated.m4v"
        ffmpeg("-i", self.dst, "-t", "5", "-i", self.dst,
               "-map", "0:v", "-map", "0:a:0", "-map", "0:a:1", "-map", "0:a:2", "-map", "1:a:3",
               "-map", "0:s", "-c", "copy", "-f", "mp4", short)
        eff = json.loads(app.report_json_file(self.root, "mkv_curator_report.json").read_text())["effective_config"]
        meta = app.ffprobe_json("ffprobe", self.src)
        error = app.output_duration_error(meta, app.ffprobe_json("ffprobe", short), app.build_plan(meta, eff), eff)
        self.assertIn("audio duration", error)
        before = self.dst.stat().st_mtime_ns
        self.run_app("--plain", "--resume")
        self.assertEqual(self.dst.stat().st_mtime_ns, before)

        # Model a stale subtitle mapping after the A/V stage succeeds.
        digest = hashlib.sha256(self.dst.read_bytes()).digest()
        state = app.state_file(self.root)
        app.update_file_state(state, self.src, self.dst, "failed")
        eff["resume"] = True
        plan = app.build_plan(meta, eff)
        plan["subs"]["fra"][0]["index"] = 999
        row = app.convert_one(self.src, self.dst, eff, "aac", state, app.log_file(self.root), meta=meta, plan=plan)
        self.assertEqual(row["failed_stage"], "mux_subtitles")
        self.assertIn("999", row["error"])
        self.assertEqual(hashlib.sha256(self.dst.read_bytes()).digest(), digest)
        self.assertFalse(list(self.root.glob(".mkv_curator-*")))

    def test_sdr_and_hdr_signaling(self):
        for hdr in (False, True):
            source = "testsrc2=s=640x360:r=24:d=1"
            if hdr:
                source += ",format=yuv420p10le"
            color = ("bt2020", "smpte2084", "bt2020nc") if hdr else ("bt709",) * 3
            source += f",setparams=color_primaries={color[0]}:color_trc={color[1]}:colorspace={color[2]}"
            ffmpeg("-y", "-f", "lavfi", "-i", source, "-c:v", "ffv1", self.src)
            fixture = app.ffprobe_json("ffprobe", self.src)["streams"][0]
            self.assertEqual((fixture["color_primaries"], fixture["color_transfer"], fixture["color_space"]), color)
            encoders = ["videotoolbox_10bit", "libx265_10bit"]
            if not hdr:
                encoders.append("videotoolbox_8bit")
            for encoder in encoders:
                with self.subTest(hdr=hdr, encoder=encoder):
                    self.dst.unlink(missing_ok=True)
                    video, = self.run_app("--plain", "--resume", "--force-encoder", encoder)
                    self.assertEqual(video["codec_tag_string"], "hvc1")
                    self.assertEqual(video["profile"], "Main 10" if "10bit" in encoder else "Main")
                    self.assertEqual((video["color_primaries"], video["color_transfer"], video["color_space"]), color)
                    report = json.loads((self.root / "mkv_curator_report.json").read_text())
                    self.assertIn("silent", report["results"][0]["warning"])

    def test_interrupt_and_resume(self):
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=8", "-c:v", "libx264",
               "-preset", "ultrafast", self.src)
        self.dst.write_bytes(b"previous output")
        digest = hashlib.sha256(self.dst.read_bytes()).digest()
        state = app.state_file(self.root)
        app.update_file_state(state, self.src, self.dst, "interrupted")
        with subprocess.Popen([*self.cmd, "--plain", "--resume", "--force-encoder", "libx265_10bit",
                               "--x265-preset", "veryslow"], stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and proc.poll() is None:
                    if list(self.root.glob(".mkv_curator-*/output.m4v")):
                        children = subprocess.check_output(["pgrep", "-P", str(proc.pid)], text=True).split()
                        proc.send_signal(signal.SIGINT)
                        break
                    time.sleep(0.05)
                else:
                    self.fail("FFmpeg did not start encoding")
                out, err = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 130, (out, err))
                for pid in children:
                    with self.assertRaises(ProcessLookupError):
                        os.kill(int(pid), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual(hashlib.sha256(self.dst.read_bytes()).digest(), digest)
        self.assertFalse(list(self.root.glob(".mkv_curator-*")))
        self.assertEqual(app.read_state(state)["files"][str(self.src)]["status"], "interrupted")
        self.run_app("--resume")
        self.assertEqual(app.read_state(state)["files"][str(self.src)]["status"], "done")

    def test_libplacebo_runtime(self):
        app.ensure_libplacebo_available("ffmpeg")

    def test_localized_movie_and_episode_tags(self):
        from mutagen.mp4 import MP4

        poster = subprocess.check_output(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=96x128",
                                          "-frames:v", "1", "-f", "image2pipe", "-vcodec", "mjpeg", "-"])
        credentials = {name: secrets.token_hex(16) for name in ("tmdb_token", "tvdb_key", "tvdb_pin")}
        self.config.write_text("[providers]\n" + "".join(f'{k}="{v}"\n' for k, v in credentials.items()))
        sub = self.root / "episode.srt"
        sub.write_text("1\n00:00:00,000 --> 00:00:00,500\nBonjour\n")
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=1",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=5.1:d=1", "-i", sub,
               "-map", "0", "-map", "1", "-map", "2", "-metadata", "title=unwanted",
               "-metadata:s:a:0", "language=fra", "-metadata:s:s:0", "language=eng",
               "-c:v", "ffv1", "-c:a", "aac", "-c:s", "srt", self.src)
        movie = self.root / "Blue.Fox.2026.MULTi.1080p.mkv"
        episode = self.root / "XYZ.2026.S01E08.mkv"
        self.src.rename(movie)
        os.link(movie, episode)
        def download(url, token=None, body=None, image=False):
            if image:
                return poster
            if "/login" in url:
                return {"data": {"token": secrets.token_hex(16)}}
            if "thetvdb.com" in url:
                if "search?" in url:
                    return {"data": [{"name": "XYZ", "year": 2026, "tvdb_id": "42"}]}
                if "/episodes/official" in url:
                    return {"data": {"episodes": [{"seasonNumber": 1, "number": 8, "id": 99}]}}
                if "/episodes/99" in url:
                    return {"data": {"seriesId": 42, "id": 99, "name": "Épisode test", "aired": "2026-03-03"}}
                return {"data": {"name": "Agence", "image": "https://artworks.thetvdb.com/test.jpg"}}
            if "search/movie" in url:
                return {"results": [{"id": 5, "title": "Blue Fox", "release_date": "2026-01-01"}]}
            return {"title": "L’été" if "fr-FR" in url else "Blue Fox", "overview": "Résumé",
                    "poster_path": "/test.jpg", "release_date": "2026-01-01",
                    "credits": {"cast": [{"name": "Exemple"}]},
                    "release_dates": {"results": [{"iso_3166_1": "FR", "release_dates": [{"certification": "12"}]}]}}

        def decoded(path):
            return subprocess.check_output(["ffmpeg", "-v", "error", "-xerror", "-i", str(path),
                                            "-map", "0:V:0", "-map", "0:a", "-f", "framemd5", "-"])
        original = app.write_tags
        checks = []
        def verify(path, *args):
            before = decoded(path)
            result = original(path, *args)
            checks.append(before == decoded(path))
            return result
        argv = ["app", "--input", str(self.root), "--config", str(self.config), "--rename", "--metadata"]
        with patch.object(sys, "argv", argv), patch.object(app.signal, "signal"), \
                patch.object(app, "download", side_effect=download), patch.object(app, "write_tags", side_effect=verify), \
                patch.dict(os.environ, {"TVDB_API_KEY": "", "TMDB_TOKEN": "", "TVDB_PIN": ""}), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(app.main(), 0, out.getvalue())
        self.assertEqual(checks, [True, True])
        for filename, kind in [("L’été (2026).m4v", 9), ("Agence 2026 S01E08.m4v", 10)]:
            path = self.root / filename
            tags = MP4(path).tags
            self.assertEqual(tags["stik"], [kind])
            self.assertEqual(tags["covr"][0], poster)
            if kind == 10:
                self.assertEqual(tags["tves"], [8])
                self.assertEqual(tags["tvsh"], ["Agence"])
                self.assertEqual(tags["©nam"], ["Épisode test"])
            else:
                self.assertEqual(tags["©nam"], ["L’été"])
                self.assertIn("----:com.apple.iTunes:iTunMOVI", tags)
                self.assertEqual(tags["----:com.apple.iTunes:iTunEXTC"][0], b"fr-movie|-12|300|")
            streams = app.ffprobe_json("ffprobe", path)["streams"]
            self.assertEqual([s["tags"]["handler_name"] for s in streams if s["codec_type"] == "audio"],
                             ["Français · Stéréo", "Français · 5.1"])
            self.assertEqual(sum(s["codec_type"] == "subtitle" for s in streams), 1)
        for path in self.root.glob("*.json*"):
            for value in credentials.values():
                self.assertNotIn(value, path.read_text())
        state = app.read_state(app.state_file(self.root))["files"]
        self.assertEqual(state[str(episode)]["provider"], "TheTVDB")
        self.assertTrue(state[str(movie)]["artwork"])
        self.assertEqual(state[str(movie)]["metadata_language"], "fr")

    def test_tagging_failure_keeps_playable_candidate(self):
        ffmpeg("-f", "lavfi", "-i", "testsrc2=s=640x360:r=24:d=1", "-c:v", "ffv1", self.src)
        def corrupt(path, *_):
            path.write_bytes(b"damaged")
            return False
        with patch.object(sys, "argv", ["app", "--input", str(self.src), "--config", str(self.config),
                                       "--metadata", "--plain"]), patch.object(app.signal, "signal"), \
                patch.object(app.Catalog, "lookup", return_value=({"title": "Test"}, None)), \
                patch.object(app, "write_tags", side_effect=corrupt), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(app.main(), 0)
        ffmpeg("-i", self.dst, "-f", "null", "-")
        row = json.loads((self.root / "mkv_curator_report.json").read_text())["results"][0]
        self.assertIn("tagging failed", row["warning"])
        self.assertEqual(row["metadata_status"], "review")
        self.assertFalse(list(self.root.glob(".mkv_curator-*")))
