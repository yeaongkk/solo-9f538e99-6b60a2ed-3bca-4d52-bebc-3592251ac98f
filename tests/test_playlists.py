"""Fast, dependency-free unit checks for window math and playlist rendering.

Run:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import unittest

from app.media import SEGMENT_DURATION, window_indices
from app.playlists import parse_media_window, render_master, render_media_playlist


class WindowMathTests(unittest.TestCase):
    def test_clamped_before_three_advances(self):
        self.assertEqual(window_indices(0), (0, 0))
        self.assertEqual(window_indices(1), (0, 1))
        self.assertEqual(window_indices(2), (0, 2))

    def test_last_three_sliding_window(self):
        self.assertEqual(window_indices(3), (0, 3))
        self.assertEqual(window_indices(4), (1, 4))
        self.assertEqual(window_indices(5), (2, 5))
        self.assertEqual(window_indices(11), (8, 11))
        self.assertEqual(window_indices(12), (9, 12))  # clamped at count


class PlaylistConsistencyTests(unittest.TestCase):
    def test_both_variant_playlists_share_window(self):
        for edge in range(1, 13):
            low = render_media_playlist("low", edge=edge,
                                        segment_duration=SEGMENT_DURATION)
            high = render_media_playlist("high", edge=edge,
                                         segment_duration=SEGMENT_DURATION)
            lp, hp = parse_media_window(low), parse_media_window(high)
            self.assertEqual(lp["sequence"], hp["sequence"], edge)
            self.assertEqual(lp["pdt"], hp["pdt"], edge)
            self.assertEqual(
                [u.rsplit("/", 1)[-1] for u in lp["uris"]],
                [u.rsplit("/", 1)[-1] for u in hp["uris"]],
                edge,
            )
            self.assertEqual(lp["durations"], hp["durations"], edge)
            self.assertTrue(all(abs(d - 2.0) < 1e-9 for d in lp["durations"]))

    def test_master_lists_high_only_when_healthy(self):
        idle = render_master(edge=0, status="idle")
        self.assertIn("low.m3u8", idle)
        self.assertNotIn("high.m3u8", idle)

        dropped = render_master(edge=5, status="dropped", missing=[4])
        self.assertIn("low.m3u8", dropped)
        self.assertNotIn("high.m3u8", dropped)
        self.assertIn("EXITED", dropped)
        self.assertIn("[4]", dropped)

        healthy = render_master(edge=5, status="healthy")
        self.assertIn("low.m3u8", healthy)
        self.assertIn("high.m3u8", healthy)
        self.assertEqual(healthy.count("#EXT-X-STREAM-INF"), 2)

    def test_playlist_uris_are_relative_to_hls_prefix(self):
        text = render_media_playlist("high", edge=5, segment_duration=2.0)
        parsed = parse_media_window(text)
        self.assertEqual(parsed["uris"], [
            "segments/high/seg_002.ts",
            "segments/high/seg_003.ts",
            "segments/high/seg_004.ts",
        ])
        self.assertEqual(parsed["sequence"], 2)


if __name__ == "__main__":
    unittest.main()
