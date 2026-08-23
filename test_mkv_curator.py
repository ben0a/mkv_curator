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


if __name__ == "__main__":
    unittest.main()
