"""Unit tests for the two-tier high body cache (app.cache).

Run:  PYTHONPATH=/tmp/pylibs python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import tempfile
import unittest

from app.cache import (
    CacheWriteError,
    HighCache,
    StaleGeneration,
    TIER_DISK,
    TIER_MEMORY,
)


class HighCacheTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="cache-test-")
        self.spool = os.path.join(self.tmp, "spool")

    def tearDown(self) -> None:
        import shutil

        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_memory_budget_holds_bodies_in_ram(self) -> None:
        cache = HighCache(memory_limit_bytes=1_000, spool_dir=self.spool)
        cache.put(0, b"a" * 400, generation=0)
        cache.put(1, b"b" * 400, generation=0)
        snap = cache.snapshot()
        self.assertEqual(snap["memory_body_bytes"], 800)
        self.assertEqual(snap["disk_body_bytes"], 0)
        self.assertEqual(snap["entry_count"], 2)
        self.assertEqual(cache.read(0), b"a" * 400)
        self.assertEqual(cache.read(1), b"b" * 400)
        self.assertEqual(snap["temp_file_read_bytes"], 0)

    def test_overflow_spills_to_disk_and_still_caches(self) -> None:
        cache = HighCache(memory_limit_bytes=1_000, spool_dir=self.spool)
        cache.put(0, b"a" * 600, generation=0)
        cache.put(1, b"b" * 600, generation=0)  # exceeds remaining 400
        cache.put(2, b"c" * 600, generation=0)  # disk again
        snap = cache.snapshot()
        self.assertEqual(snap["memory_body_bytes"], 600)
        self.assertEqual(snap["disk_body_bytes"], 1200)
        self.assertEqual(snap["disk_entry_count"], 2)
        self.assertEqual(snap["spill_to_disk_count"], 2)
        self.assertEqual(snap["temp_file_write_bytes"], 1200)
        # Disk reads return the exact body and are counted.
        self.assertEqual(cache.read(1), b"b" * 600)
        self.assertEqual(cache.read(2), b"c" * 600)
        self.assertEqual(cache.snapshot()["temp_file_read_bytes"], 1200)
        # Temp files really exist on disk.
        for seg in (1, 2):
            path = cache.get_entry(seg).disk_path
            self.assertTrue(os.path.isfile(path))

    def test_single_segment_over_budget_is_cached_on_disk(self) -> None:
        cache = HighCache(memory_limit_bytes=100, spool_dir=self.spool)
        entry = cache.put(0, b"x" * 5_000, generation=0)
        self.assertEqual(entry.tier, TIER_DISK)
        self.assertEqual(entry.size, 5_000)
        snap = cache.snapshot()
        self.assertEqual(snap["memory_body_bytes"], 0)
        self.assertEqual(snap["disk_body_bytes"], 5_000)
        self.assertEqual(cache.read(0), b"x" * 5_000)

    def test_concurrent_reservations_share_the_budget(self) -> None:
        cache = HighCache(memory_limit_bytes=1_000, spool_dir=self.spool)
        self.assertTrue(cache.reserve_memory(400))
        self.assertTrue(cache.reserve_memory(600))
        # Budget fully reserved (committed 0 + reserved 1000 == limit).
        self.assertFalse(cache.reserve_memory(1))
        self.assertEqual(cache.memory_available(), 0)
        cache.release_reservation(400)
        self.assertEqual(cache.memory_available(), 400)
        self.assertTrue(cache.reserve_memory(400))
        # Committing a reserved body settles the reservation and occupies RAM.
        cache.put(0, b"a" * 400, generation=0, reserved=400)
        snap = cache.snapshot()
        self.assertEqual(snap["memory_body_bytes"], 400)
        self.assertEqual(snap["memory_reserved_inflight_bytes"], 600)

    def test_put_decides_tier_against_current_budget(self) -> None:
        cache = HighCache(memory_limit_bytes=1_000, spool_dir=self.spool)
        # A reservation does not commit bytes; actual placement is at put().
        cache.reserve_memory(900)
        entry = cache.put(0, b"a" * 200, generation=0, reserved=900)
        # Reservation released, only 200 bytes committed -> fits in RAM.
        self.assertEqual(entry.tier, TIER_MEMORY)
        self.assertEqual(cache.snapshot()["memory_reserved_inflight_bytes"], 0)
        self.assertEqual(cache.snapshot()["memory_body_bytes"], 200)

    def test_write_failure_injection_raises_and_retriable(self) -> None:
        cache = HighCache(memory_limit_bytes=10, spool_dir=self.spool)
        cache.arm_write_failures(1)
        with self.assertRaises(CacheWriteError):
            cache.put(0, b"a" * 50, generation=0)
        # Nothing was retained and no temp file leaked.
        self.assertIsNone(cache.get_entry(0))
        self.assertEqual(cache.snapshot()["write_failures"], 1)
        if os.path.isdir(self.spool):
            self.assertEqual(os.listdir(self.spool), [])
        # The next write under the normal rules succeeds (retry path).
        entry = cache.put(0, b"a" * 50, generation=0)
        self.assertEqual(entry.tier, TIER_DISK)
        self.assertEqual(cache.read(0), b"a" * 50)

    def test_reset_clears_memory_and_unlinks_temp_files(self) -> None:
        cache = HighCache(memory_limit_bytes=500, spool_dir=self.spool)
        cache.put(0, b"a" * 400, generation=0)
        cache.put(1, b"b" * 600, generation=0)  # disk
        disk_path = cache.get_entry(1).disk_path
        self.assertTrue(os.path.isfile(disk_path))
        self.assertEqual(cache.read(1), b"b" * 600)
        cache.reset(generation=1)
        snap = cache.snapshot()
        self.assertEqual(snap["entry_count"], 0)
        self.assertEqual(snap["memory_body_bytes"], 0)
        self.assertEqual(snap["disk_body_bytes"], 0)
        # Round-local temp-file I/O accounting restarts on reset.
        self.assertEqual(snap["temp_file_write_bytes"], 0)
        self.assertEqual(snap["temp_file_read_bytes"], 0)
        self.assertEqual(snap["temp_files_created"], 0)
        self.assertEqual(snap["spill_to_disk_count"], 0)
        self.assertFalse(os.path.exists(disk_path))

    def test_late_stale_body_is_discarded_with_temp_file(self) -> None:
        cache = HighCache(memory_limit_bytes=10, spool_dir=self.spool)
        cache.reset(generation=2)
        with self.assertRaises(StaleGeneration):
            cache.put(0, b"a" * 500, generation=1)
        self.assertIsNone(cache.get_entry(0))
        # The stale disk body was unlinked; no temp file leaks.
        if os.path.isdir(self.spool):
            self.assertEqual(os.listdir(self.spool), [])
        # A current-generation body is accepted afterwards.
        entry = cache.put(0, b"a" * 500, generation=2)
        self.assertEqual(entry.tier, TIER_DISK)

    def test_remove_unlinks_disk_entry(self) -> None:
        cache = HighCache(memory_limit_bytes=10, spool_dir=self.spool)
        cache.put(3, b"z" * 300, generation=0)
        path = cache.get_entry(3).disk_path
        self.assertTrue(os.path.isfile(path))
        self.assertTrue(cache.remove(3))
        self.assertFalse(os.path.exists(path))
        self.assertIsNone(cache.get_entry(3))

    def test_refetch_replaces_previous_body(self) -> None:
        cache = HighCache(memory_limit_bytes=1_000, spool_dir=self.spool)
        cache.put(0, b"a" * 400, generation=0)
        cache.put(0, b"b" * 1_100, generation=0)  # now over budget -> disk
        entry = cache.get_entry(0)
        self.assertEqual(entry.tier, TIER_DISK)
        self.assertEqual(cache.read(0), b"b" * 1_100)
        self.assertEqual(cache.snapshot()["entry_count"], 1)


if __name__ == "__main__":
    unittest.main()
