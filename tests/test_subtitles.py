import json
import os
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from py100mbify import (
    extract_mkv_fonts,
    format_ass_time,
    format_srt_time,
    inspect_subtitle_and_fonts,
    parse_ass_time,
    parse_srt_time,
    run_ffmpeg_pass,
    slice_and_shift_ass,
    slice_and_shift_srt,
)


class SubtitleAndFontTests(unittest.TestCase):
    def test_ass_time_parsing_and_formatting_carry(self):
        self.assertAlmostEqual(parse_ass_time("1:02:03.45"), 3723.45, places=2)
        self.assertEqual(format_ass_time(3723.45), "1:02:03.45")
        # Rounding centiseconds should carry cleanly into seconds and minutes
        self.assertEqual(format_ass_time(59.996), "0:01:00.00")
        self.assertEqual(format_ass_time(-2.5), "0:00:00.00")

    def test_srt_single_segment_and_speed_adjustment(self):
        srt_content = (
            "1\n00:00:05,000 --> 00:00:09,000\nOutside before\n\n"
            "2\n00:00:08,000 --> 00:00:14,000\nStraddles start\n\n"
            "3\n00:00:18,000 --> 00:00:24,000\nStraddles end\n\n"
            "4\n00:00:25,000 --> 00:00:30,000\nOutside after\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            in_srt = os.path.join(tmpdir, "in.srt")
            out_srt = os.path.join(tmpdir, "out.srt")
            with open(in_srt, "w", encoding="utf-8") as f:
                f.write(srt_content)

            # Single segment [10s, 20s] at 2.0x playback speed -> output timeline [0s, 5s]
            slice_and_shift_srt(in_srt, out_srt, [(10.0, 20.0)], speed=2.0)

            with open(out_srt, "r", encoding="utf-8") as f:
                result = f.read()

            self.assertIn("1\n00:00:00,000 --> 00:00:02,000\nStraddles start", result)
            self.assertIn("2\n00:00:04,000 --> 00:00:05,000\nStraddles end", result)
            self.assertNotIn("Outside before", result)
            self.assertNotIn("Outside after", result)

    def test_srt_multi_segment_concatenation(self):
        srt_content = (
            "1\n00:00:12,000 --> 00:00:14,000\nFirst clip line\n\n"
            "2\n00:00:42,000 --> 00:00:45,000\nSecond clip line\n"
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            in_srt = os.path.join(tmpdir, "in.srt")
            out_srt = os.path.join(tmpdir, "out.srt")
            with open(in_srt, "w", encoding="utf-8") as f:
                f.write(srt_content)

            # Segment 1: 10..20 (10s) -> output 0..10
            # Segment 2: 40..50 (10s) -> output 10..20
            slice_and_shift_srt(in_srt, out_srt, [(10.0, 20.0), (40.0, 50.0)], speed=1.0)

            with open(out_srt, "r", encoding="utf-8") as f:
                result = f.read()

            self.assertIn("1\n00:00:02,000 --> 00:00:04,000\nFirst clip line", result)
            self.assertIn("2\n00:00:12,000 --> 00:00:15,000\nSecond clip line", result)

    def test_ass_preserves_styles_tags_and_shifts_multiple_segments(self):
        ass_content = (
            "[Script Info]\n"
            "Title: Styled Sample\n"
            "ScriptType: v4.00+\n"
            "PlayResX: 1920\n"
            "PlayResY: 1080\n\n"
            "[V4+ Styles]\n"
            "Format: Name, Fontname, Fontsize, PrimaryColour, Bold, Alignment\n"
            "Style: SignStyle,CustomDisplayFont,72,&H0000FFFF,-1,8\n\n"
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Comment: 0,0:00:00.00,0:00:05.00,SignStyle,,0,0,0,,Keep comments untouched\n"
            "Dialogue: 0,0:00:10.00,0:00:16.00,SignStyle,,0,0,40,,{\\pos(960,120)\\fad(200,200)}Seg 1, text with comma\n"
            "Dialogue: 0,0:00:20.00,0:00:22.00,SignStyle,,0,0,40,,Cut out dialogue\n"
            "Dialogue: 0,0:00:31.00,0:00:34.00,SignStyle,,0,0,40,,{\\c&HFF0000&}Seg 2 line\n"
        )
        # Segment 1: 10..15 (5s -> 0..5); Event 1 clips at 15s -> 0:00:00.00 to 0:00:05.00
        # Segment 2: 30..35 (5s -> 5..10); Event 3 shifts -> 0:00:06.00 to 0:00:09.00
        segments = [(10.0, 15.0), (30.0, 35.0)]

        with tempfile.TemporaryDirectory() as tmpdir:
            in_ass = os.path.join(tmpdir, "in.ass")
            out_ass = os.path.join(tmpdir, "out.ass")
            with open(in_ass, "w", encoding="utf-8") as f:
                f.write(ass_content)

            slice_and_shift_ass(in_ass, out_ass, segments, speed=1.0)

            with open(out_ass, "r", encoding="utf-8") as f:
                result = f.read()

            self.assertIn("PlayResX: 1920", result)
            self.assertIn("Style: SignStyle,CustomDisplayFont,72,&H0000FFFF,-1,8", result)
            self.assertIn("Comment: 0,0:00:00.00,0:00:05.00,SignStyle,,0,0,0,,Keep comments untouched", result)
            self.assertIn(
                "Dialogue: 0,0:00:00.00,0:00:05.00,SignStyle,,0,0,40,,{\\pos(960,120)\\fad(200,200)}Seg 1, text with comma",
                result,
            )
            self.assertIn(
                "Dialogue: 0,0:00:06.00,0:00:09.00,SignStyle,,0,0,40,,{\\c&HFF0000&}Seg 2 line",
                result,
            )
            self.assertNotIn("Cut out dialogue", result)

    def test_ass_event_spanning_two_segments_splits_into_two_dialogues(self):
        ass_content = (
            "[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:05.00,0:00:25.00,Default,,0,0,0,,Long spanning subtitle\n"
        )
        # Segment 1: 8..12 (4s -> 0..4)
        # Segment 2: 20..24 (4s -> 4..8)
        with tempfile.TemporaryDirectory() as tmpdir:
            in_ass = os.path.join(tmpdir, "in.ass")
            out_ass = os.path.join(tmpdir, "out.ass")
            with open(in_ass, "w", encoding="utf-8") as f:
                f.write(ass_content)

            slice_and_shift_ass(in_ass, out_ass, [(8.0, 12.0), (20.0, 24.0)], speed=1.0)

            with open(out_ass, "r", encoding="utf-8") as f:
                result = f.read()

            self.assertIn("Dialogue: 0,0:00:00.00,0:00:04.00,Default,,0,0,0,,Long spanning subtitle", result)
            self.assertIn("Dialogue: 0,0:00:04.00,0:00:08.00,Default,,0,0,0,,Long spanning subtitle", result)

    @patch("py100mbify.subprocess.run")
    def test_inspect_subtitle_and_fonts_detects_ass_and_font_attachments(self, mock_run):
        probe_payload = {
            "streams": [
                {"index": 0, "codec_type": "video", "codec_name": "h264"},
                {"index": 1, "codec_type": "audio", "codec_name": "aac"},
                {"index": 2, "codec_type": "subtitle", "codec_name": "ass"},
                {"index": 3, "codec_type": "attachment", "tags": {"filename": "CustomFont.ttf"}},
                {"index": 4, "codec_type": "attachment", "tags": {"FILENAME": "BoldFont.OTF"}},
                {"index": 5, "codec_type": "attachment", "tags": {"filename": "cover.jpg"}},
            ]
        }
        mock_run.return_value = MagicMock(stdout=json.dumps(probe_payload))

        sub_codec, fonts = inspect_subtitle_and_fonts("sample.mkv")
        self.assertEqual(sub_codec, "ass")
        self.assertEqual(fonts, [(3, "CustomFont.ttf"), (4, "BoldFont.OTF")])

    @patch("py100mbify.subprocess.run")
    def test_extract_mkv_fonts_writes_nonempty_fonts(self, mock_run):
        def fake_dump(cmd, **kwargs):
            dump_flag = next(arg for arg in cmd if arg.startswith("-dump_attachment:"))
            dest_idx = cmd.index(dump_flag) + 1
            dest_path = cmd[dest_idx]
            with open(dest_path, "wb") as f:
                f.write(b"\x00\x01\x00\x00FAKE_TTF_DATA")
            return MagicMock(returncode=1)

        mock_run.side_effect = fake_dump

        with tempfile.TemporaryDirectory() as tmpdir:
            fonts_dir = os.path.join(tmpdir, "fonts_123")
            result_dir = extract_mkv_fonts("sample.mkv", fonts_dir, [(3, "CustomFont.ttf")])
            self.assertEqual(result_dir, fonts_dir)
            self.assertTrue(os.path.exists(os.path.join(fonts_dir, "3_CustomFont.ttf")))

    @patch("py100mbify.subprocess.run")
    def test_run_ffmpeg_pass_includes_fontsdir_for_ass_burnin(self, mock_run):
        args_obj = MagicMock(
            input_file="input.mkv",
            prepend_filters=None,
            rotate=None,
            speed=1.0,
            hard_sub=True,
            scale=None,
            scaler=None,
            fps=None,
            append_filters=None,
            threads=4,
            target_web=False,
            proto=30,
            mute=True,
            audio_bitrate=192,
            keep_metadata=False,
            print_mode=False,
        )
        cfg = {
            "filter_complex": None,
            "segments": [(0.0, 10.0)],
            "raw_duration": 10.0,
            "effective_duration": 10.0,
            "adjusted_sub": "/tmp/cut_sub_1.ass",
            "fonts_dir": "/tmp/fonts_1",
            "src_w": 1920,
            "src_h": 1080,
            "src_fps": 24.0,
            "has_audio": False,
            "format": "mp4",
            "video_bitrate": 2000,
            "log_prefix": "/tmp/passlog",
            "out_path": "/tmp/out.mp4",
        }

        run_ffmpeg_pass(1, args_obj, cfg)
        called_cmd = mock_run.call_args[0][0]
        vf_index = called_cmd.index("-vf") + 1
        vf_value = called_cmd[vf_index]
        self.assertIn("subtitles=", vf_value)
        self.assertIn("fontsdir=", vf_value)
        self.assertIn("-sn", called_cmd)


if __name__ == "__main__":
    unittest.main()