import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock, patch

from upstox_dashboard import SnapshotCache


class SnapshotTests(unittest.TestCase):
    def wait_for_update(self, cache):
        deadline = time.monotonic() + 2
        while cache.running and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertFalse(cache.running)

    def test_slow_feed_keeps_previous_result_and_does_not_queue_work(self):
        gate = threading.Event()
        def build():
            gate.wait(3)
            return "new"

        cache = SnapshotCache(Mock(side_effect=build))
        old = cache.current = (time.monotonic() - 20, "old")
        try:
            with ThreadPoolExecutor(8) as pool:
                reads = [pool.submit(cache.get) for _ in range(20)]
                for read in reads:
                    self.assertEqual(read.result(timeout=1), (old, True))
        finally:
            gate.set()
        self.wait_for_update(cache)
        self.assertEqual(cache.get(), (cache.current, False))
        self.assertEqual(cache.current[1], "new")
        cache.build.assert_called_once()

    def test_error_retries_without_discarding_snapshot(self):
        cache = SnapshotCache(Mock(side_effect=[TimeoutError(), "recovered"]))
        old = cache.current = (time.monotonic(), "good")
        with patch("sys.stderr"):
            cache.get()
            self.wait_for_update(cache)
        self.assertEqual(cache.get(), (old, True))
        cache.build.assert_called_once()
        cache.refresh = 0
        cache.get()
        self.wait_for_update(cache)
        self.assertEqual(cache.current[1], "recovered")
        self.assertFalse(cache.failed)

    def test_first_read_starts_refresh_without_waiting(self):
        cache = SnapshotCache(lambda: "ready")
        self.assertEqual(cache.get(), (None, False))
        self.wait_for_update(cache)
        self.assertEqual(cache.get()[0][1], "ready")
