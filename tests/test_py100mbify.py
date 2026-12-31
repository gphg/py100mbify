import argparse
import unittest
from unittest.mock import patch

from py100mbify import (
    calculate_bitrates,
    get_time_in_seconds,
    parse_overlay_specs,
    run_ffmpeg_pass,
)


class TestPy100MbifyLogic(unittest.TestCase):
    """Tests the core calculation and parsing logic of py100mbify, independent of FFmpeg execution."""

    def test_get_time_in_seconds_parsing(self):
        self.assertEqual(get_time_in_seconds("90.5"), 90.5)
        self.assertEqual(get_time_in_seconds("00:01:30.000"), 90.0)
        self.assertEqual(get_time_in_seconds("01:00:00"), 3600.0)
        self.assertEqual(get_time_in_seconds(None), 0.0)

    def test_calculate_bitrates_no_audio(self):
        # 125 MiB over 1024 seconds is 1024 kbps before the 5% container margin.
        total, video = calculate_bitrates(
            size_mib=125, effective_duration=1024, audio_kbps=96, is_audio_enabled=False
        )
        self.assertAlmostEqual(total, 972.8)
        self.assertAlmostEqual(video, 972.8)

    def test_calculate_bitrates_with_audio(self):
        total, video = calculate_bitrates(
            size_mib=125, effective_duration=1024, audio_kbps=96, is_audio_enabled=True
        )
        self.assertAlmostEqual(total, 972.8)
        self.assertAlmostEqual(video, 876.8)

    def test_bitrate_too_low(self):
        # After audio, only 28.5184 kbps remains. Only the video rate is clamped.
        total, video = calculate_bitrates(
            size_mib=2, effective_duration=128, audio_kbps=96, is_audio_enabled=True
        )
        self.assertAlmostEqual(total, 124.5184)
        self.assertEqual(video, 50)

    def test_parse_overlay_specs(self):
        self.assertEqual(
            parse_overlay_specs(["logo.png", "watermark.png;overlay=x=10:y=20"]),
            [
                {"path": "logo.png", "filter": "overlay"},
                {"path": "watermark.png", "filter": "overlay=x=10:y=20"},
            ],
        )

    def test_parse_overlay_specs_rejects_empty_path(self):
        with self.assertRaises(Exception):
            parse_overlay_specs([";overlay=x=5"])


class TestTargetWebFilterChain(unittest.TestCase):
    """Tests FFmpeg command generation for --target-web with video filters."""

    def _make_args(self, **overrides):
        defaults = {
            "input_file": "input.mp4",
            "prepend_filters": None,
            "hard_sub": False,
            "rotate": None,
            "speed": 1.0,
            "scale": None,
            "scaler": None,
            "fps": None,
            "append_filters": None,
            "threads": 4,
            "target_web": False,
            "proto": None,
            "mute": False,
            "audio_bitrate": 192,
            "keep_metadata": False,
            "print_mode": False,
        }
        defaults.update(overrides)
        return argparse.Namespace(**defaults)

    def _make_cfg(self, **overrides):
        defaults = {
            "segments": [(0.0, 30.0)],
            "clip_duration": 30.0,
            "effective_duration": 30.0,
            "raw_duration": 30.0,
            "video_bitrate": 1500.0,
            "src_w": 1920,
            "src_h": 1080,
            "src_fps": 60.0,
            "log_prefix": "passlog_test",
            "out_path": "output.webm",
            "filter_complex": None,
            "video_map": None,
            "audio_map": None,
            "adjusted_srt": None,
            "has_audio": True,
            "format": "webm",
            "overlay_specs": [],
        }
        defaults.update(overrides)
        return defaults

    def _capture_cmd(self, args, cfg, pass_number=2):
        with patch("py100mbify.subprocess.run") as mock_run:
            run_ffmpeg_pass(pass_number, args, cfg)
            mock_run.assert_called_once()
            return mock_run.call_args[0][0]

    def test_target_web_appends_format_yuv420p_and_colorspace_with_vf(self):
        args = self._make_args(scale=720, fps=30.0, append_filters="eq=contrast=1.1", target_web=True)
        cfg = self._make_cfg()
        cmd = self._capture_cmd(args, cfg)

        vf_idx = cmd.index("-vf")
        vf_val = cmd[vf_idx + 1]
        self.assertTrue(vf_val.endswith(",format=yuv420p"), vf_val)
        self.assertIn("scale=-2:720:flags=bicubic", vf_val)
        self.assertIn("fps=30.0", vf_val)
        self.assertIn("eq=contrast=1.1", vf_val)

        for flag, val in [
            ("-pix_fmt", "yuv420p"),
            ("-profile:v", "0"),
            ("-colorspace", "bt709"),
            ("-color_primaries", "bt709"),
            ("-color_trc", "bt709"),
        ]:
            idx = cmd.index(flag)
            self.assertEqual(cmd[idx + 1], val)

    def test_target_web_does_not_duplicate_trailing_format_yuv420p(self):
        args = self._make_args(scale=720, append_filters="format=yuv420p", target_web=True)
        cfg = self._make_cfg()
        cmd = self._capture_cmd(args, cfg)

        vf_val = cmd[cmd.index("-vf") + 1]
        self.assertEqual(vf_val.count("format=yuv420p"), 1)

    def test_target_web_appends_format_yuv420p_to_filter_complex_segments(self):
        args = self._make_args(scale=720, target_web=True)
        cfg = self._make_cfg(
            filter_complex="[0:v]trim=start=0.000:end=5.000,setpts=PTS-STARTPTS[v0];[v0]concat=n=1:v=1:a=0[vseg]",
            video_map="[vseg]",
            audio_map=None,
            has_audio=False,
        )
        cmd = self._capture_cmd(args, cfg)

        fc_val = cmd[cmd.index("-filter_complex") + 1]
        self.assertIn("[vseg]scale=-2:720:flags=bicubic,format=yuv420p[vfinal]", fc_val)
        self.assertEqual(cmd[cmd.index("-map") + 1], "[vfinal]")

    def test_target_web_appends_format_yuv420p_after_overlays(self):
        args = self._make_args(scale=720, target_web=True)
        cfg = self._make_cfg(
            overlay_specs=[{"path": "logo.png", "filter": "overlay=x=10:y=10"}],
            audio_map=None,
            has_audio=False,
        )
        cmd = self._capture_cmd(args, cfg)

        fc_val = cmd[cmd.index("-filter_complex") + 1]
        self.assertTrue(fc_val.endswith(";[vov0]format=yuv420p[vweb]"), fc_val)
        self.assertEqual(cmd[cmd.index("-map") + 1], "[vweb]")

    def test_webm_without_target_web_does_not_force_web_flags(self):
        args = self._make_args(scale=720, target_web=False)
        cfg = self._make_cfg()
        cmd = self._capture_cmd(args, cfg)

        vf_val = cmd[cmd.index("-vf") + 1]
        self.assertNotIn("format=yuv420p", vf_val)
        self.assertNotIn("-colorspace", cmd)
        self.assertNotIn("-color_primaries", cmd)
        self.assertNotIn("-color_trc", cmd)


if __name__ == '__main__':
    unittest.main()
