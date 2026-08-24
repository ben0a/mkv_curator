import unittest
from pathlib import Path

import mkv_curator


def base_eff():
    return {
        "mp4_chapters": "drop",
        "map_metadata": False,
        "audio_mode": "stereo_plus_multichannel",
        "vt_quality": 50,
        "x265_preset": "slow",
        "x265_crf_hdr": 20,
    }


def base_plan(subs):
    return {
        "audio": {"fra": None, "eng": None},
        "subs": {"fra": subs, "eng": []},
        "encoder_key": "videotoolbox_10bit",
        "vt_quality": 50,
    }


class BuildCmdInterleaveTests(unittest.TestCase):
    def test_mov_text_subtitles_add_interleave_guard_before_output(self):
        plan = base_plan([
            {
                "index": 3,
                "codec_name": "subrip",
                "disposition": {"forced": 1},
                "tags": {"title": "Forced"},
            }
        ])

        cmd = mkv_curator.build_cmd(
            "ffmpeg",
            Path("source.mkv"),
            Path("output.m4v"),
            plan,
            "aac",
            base_eff(),
        )

        self.assertIn("-max_interleave_delta", cmd)
        option_index = cmd.index("-max_interleave_delta")
        self.assertEqual(
            cmd[option_index + 1],
            mkv_curator.MOV_TEXT_MAX_INTERLEAVE_DELTA_US,
        )
        self.assertLess(option_index, cmd.index("-map"))
        self.assertLess(option_index, len(cmd) - 1)

    def test_no_subtitles_omits_interleave_guard(self):
        cmd = mkv_curator.build_cmd(
            "ffmpeg",
            Path("source.mkv"),
            Path("output.m4v"),
            base_plan([]),
            "aac",
            base_eff(),
        )

        self.assertNotIn("-max_interleave_delta", cmd)

    def test_first_stage_omits_subtitles_when_disabled(self):
        cmd = mkv_curator.build_cmd(
            "ffmpeg",
            Path("source.mkv"),
            Path("encoded.m4v"),
            base_plan([
                {
                    "index": 3,
                    "codec_name": "subrip",
                    "disposition": {"forced": 1},
                    "tags": {"title": "Forced"},
                }
            ]),
            "aac",
            base_eff(),
            include_subtitles=False,
        )

        self.assertNotIn("-max_interleave_delta", cmd)
        self.assertNotIn("mov_text", cmd)
        self.assertNotIn("0:3", cmd)

    def test_subtitle_mux_command_copies_encoded_media_and_maps_subtitles(self):
        plan = base_plan([
            {
                "index": 3,
                "codec_name": "subrip",
                "disposition": {"forced": 1},
                "tags": {"title": "Forced"},
            }
        ])
        plan["audio"] = {
            "fra": {"index": 1, "channels": 6},
            "eng": {"index": 2, "channels": 6},
        }

        cmd = mkv_curator.build_subtitle_mux_cmd(
            "ffmpeg",
            Path("source.mkv"),
            Path("encoded.m4v"),
            Path("output.m4v"),
            plan,
            base_eff(),
        )

        option_index = cmd.index("-max_interleave_delta")
        self.assertLess(option_index, cmd.index("-map"))
        self.assertIn("0:a?", cmd)
        self.assertIn("1:3", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertIn("-metadata:s:a:0", cmd)
        self.assertIn("language=fra", cmd)
        self.assertIn("title=French Stereo", cmd)
        self.assertIn("-metadata:s:a:3", cmd)
        self.assertIn("language=eng", cmd)
        self.assertIn("title=English 6ch", cmd)
        self.assertEqual(cmd[cmd.index("-disposition:a:0") + 1], "default")

    def test_duration_validation_rejects_short_output_audio(self):
        error = mkv_curator.output_duration_error(
            {"format": {"duration": "1000.0"}},
            {
                "streams": [
                    {"codec_type": "video", "duration": "1000.0"},
                    {"codec_type": "audio", "duration": "100.0"},
                ]
            },
        )

        self.assertIn("audio duration", error)


if __name__ == "__main__":
    unittest.main()
