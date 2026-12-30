import unittest

from py100mbify import calculate_bitrates, get_time_in_seconds, parse_overlay_specs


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


if __name__ == '__main__':
    unittest.main()
