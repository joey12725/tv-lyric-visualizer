"""A slow viewer is thinned to the next keyframe, never buffered without a cap."""

import unittest

from portal.engine import HARD_BYTES, HARD_MEDIA_S, VideoClient


class PressureTest(unittest.TestCase):
    def test_nonkeyframes_drop_and_a_keyframe_resumes(self):
        client = VideoClient(fps=30)
        for i in range(300):
            client.push(b"f" * 1500, keyframe=False, media_time=i / 30, duration=1 / 30)
        self.assertFalse(client.dropped)
        self.assertLessEqual(client.media_queued, HARD_MEDIA_S + 1 / 30)
        self.assertLess(client.bytes, HARD_BYTES)
        self.assertGreater(client.dropped_frames, 100)
        self.assertLess(client.queue.qsize(), 80)

        client.push(b"K" * 1500, keyframe=True, media_time=20.0, duration=1 / 30)
        payloads = []
        while not client.queue.empty():
            payloads.append(client.queue.get_nowait())
        self.assertIn(b"K" * 1500, payloads)
        self.assertTrue(any(isinstance(p, str) and '"type": "drop"' in p for p in payloads))
        self.assertFalse(client.dropped)

    def test_keyframes_cannot_grow_the_queue_without_bound(self):
        client = VideoClient(fps=30)
        for i in range(5000):
            client.push(b"K" * 4000, keyframe=True, media_time=i / 30, duration=1 / 30)
        self.assertFalse(client.dropped)
        self.assertLessEqual(client.media_queued, HARD_MEDIA_S + 1 / 30)
        self.assertLess(client.bytes, HARD_BYTES)
        self.assertLess(client.queue.qsize(), 80)

    def test_disconnect_only_when_nothing_moves(self):
        client = VideoClient(fps=30)
        client.media_queued = 0.5
        client.last_progress = client._now() - 30
        self.assertTrue(client.stalled())
        client.media_queued = 0.0
        client._blocked_since = None
        self.assertFalse(client.stalled())
        # a hidden tab is paused on purpose
        client.hidden = True
        client.media_queued = 1.0
        client.last_progress = client._now() - 30
        self.assertFalse(client.stalled())


if __name__ == "__main__":
    unittest.main()
