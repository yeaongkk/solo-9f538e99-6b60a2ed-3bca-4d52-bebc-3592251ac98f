"""High-tier segment body cache with a configurable in-memory byte budget.

The edge node must still be able to publish the high playlist while its
memory is tight. This module implements the high-tier body store used by the
ingester (:mod:`app.engine`):

* ``memory_limit_bytes`` is the hard budget for the *sum of retained TS
  bodies held in RAM*. Concurrent prefetches share the same budget: a fetch
  that would overflow it is spooled to a local temporary file instead. The
  budget also counts bytes reserved by in-flight prefetches, so several
  workers can never commit more memory than the cap in aggregate.
* A single segment larger than the whole budget is still cached — it is
  written straight to a temp file on disk.
* Bodies therefore live either in memory (``bytes``) or in a local temp
  file. The module counts the actual bytes written to / read from the temp
  files and the current memory/disk occupancy, so ``/api/state`` can report
  both.
* Reset drops every entry of the current round: memory bodies are released
  and temp files are unlinked. A late body from an older round (the fetch
  worker's generation no longer matches) is discarded together with its
  temp file.
* A deterministic write-failure injection hook (``arm_write_failures``)
  lets the verification harness prove the "disk write failure -> retry with
  the normal fetch rules, other ready segments keep downloading" path on a
  real local stack.

The module is stdlib-only, matching the rest of the engine.
"""
from __future__ import annotations

import os
import tempfile
import threading
from dataclasses import dataclass
from typing import Any, Callable

# A body smaller than or equal to the remaining memory budget stays in RAM;
# anything else is spooled to disk.
TIER_MEMORY = "memory"
TIER_DISK = "disk"


class CacheWriteError(OSError):
    """Raised when a body cannot be persisted to the on-disk temp file."""


class StaleGeneration(RuntimeError):
    """A worker from an older round tried to commit after a reset."""

    def __init__(self, index: int, generation: int):
        super().__init__(f"stale body for segment {index} generation={generation}")
        self.index = index
        self.generation = generation


@dataclass
class CacheEntry:
    """One retained high-tier TS body, held either in RAM or on disk."""

    index: int
    size: int
    tier: str
    generation: int
    memory: bytes | None = None
    disk_path: str | None = None

    def cleanup(self) -> None:
        """Release the body; unlink the temp file when spooled on disk."""
        self.memory = None
        if self.disk_path is not None:
            try:
                os.unlink(self.disk_path)
            except FileNotFoundError:
                pass
            except OSError:
                # Cleanup must never crash the worker; a leftover file is
                # reclaimed on the next reset/close.
                pass
            self.disk_path = None


class HighCache:
    """Thread-safe two-tier (memory/disk) body cache with a RAM budget."""

    def __init__(
        self,
        memory_limit_bytes: int,
        spool_dir: str,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.memory_limit = max(0, int(memory_limit_bytes))
        self.spool_dir = os.path.abspath(spool_dir)
        self._lock = threading.RLock()
        self._entries: dict[int, CacheEntry] = {}
        # Generation of the current drill round; reset() bumps it.
        self._generation = 0
        # RAM held by committed memory-tier bodies.
        self._mem_bytes = 0
        # RAM reserved by in-flight prefetches planning to land in memory.
        self._mem_reserved = 0
        # Actual bytes written to / read from on-disk temp files.
        self._disk_write_bytes = 0
        self._disk_read_bytes = 0
        self._disk_files_created = 0
        self._spill_count = 0
        self._write_failures = 0
        # Remaining forced temp-file write failures (verification hook).
        self._forced_write_failures = 0
        self._clock = clock

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    # -- introspection ------------------------------------------------------
    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            disk_entries = [e for e in self._entries.values()
                            if e.tier == TIER_DISK]
            mem_entries = [e for e in self._entries.values()
                           if e.tier == TIER_MEMORY]
            disk_bytes = sum(e.size for e in disk_entries)
            return {
                "generation": self._generation,
                "memory_limit_bytes": self.memory_limit,
                "memory_body_bytes": self._mem_bytes,
                "memory_reserved_inflight_bytes": self._mem_reserved,
                "memory_used_bytes": self._mem_bytes + self._mem_reserved,
                "disk_body_bytes": disk_bytes,
                "memory_entry_count": len(mem_entries),
                "disk_entry_count": len(disk_entries),
                "entry_count": len(self._entries),
                "spool_dir": self.spool_dir,
                "temp_file_write_bytes": self._disk_write_bytes,
                "temp_file_read_bytes": self._disk_read_bytes,
                "temp_files_created": self._disk_files_created,
                "spill_to_disk_count": self._spill_count,
                "write_failures": self._write_failures,
                "forced_write_failures_remaining": self._forced_write_failures,
                "segments": [
                    {
                        "index": e.index,
                        "tier": e.tier,
                        "size": e.size,
                        "disk_path": e.disk_path,
                    }
                    for e in sorted(self._entries.values(), key=lambda x: x.index)
                ],
            }

    # -- memory budget (shared by concurrent prefetches) --------------------
    def memory_available(self) -> int:
        with self._lock:
            return max(0, self.memory_limit - self._mem_bytes - self._mem_reserved)

    def reserve_memory(self, wanted: int) -> bool:
        """Reserve RAM for an in-flight prefetch when the budget allows it.

        Returns ``False`` when the body should be fetched straight onto disk;
        even then the fetch proceeds (a single over-budget segment is still
        cached), it simply never occupies RAM.
        """
        with self._lock:
            if wanted <= 0:
                return False
            if self._mem_bytes + self._mem_reserved + wanted <= self.memory_limit:
                self._mem_reserved += wanted
                return True
            return False

    def release_reservation(self, reserved: int) -> None:
        if reserved <= 0:
            return
        with self._lock:
            self._mem_reserved = max(0, self._mem_reserved - reserved)

    # -- write-failure injection (verification hook) ------------------------
    def arm_write_failures(self, count: int) -> dict[str, Any]:
        """Force the next ``count`` temp-file writes to fail.

        Used by the end-to-end write-failure test; production callers leave
        this at zero.
        """
        with self._lock:
            self._forced_write_failures = max(0, int(count))
            return {"forced_write_failures_remaining": self._forced_write_failures}

    def write_failures_remaining(self) -> int:
        with self._lock:
            return self._forced_write_failures

    # -- low-level disk spool ----------------------------------------------
    def _ensure_spool_dir(self) -> None:
        try:
            os.makedirs(self.spool_dir, exist_ok=True)
        except OSError as exc:
            raise CacheWriteError(
                f"cannot create spool dir {self.spool_dir}: {exc}") from exc

    def _write_temp_file(self, data: bytes) -> str:
        """Persist ``data`` to a fresh temp file, honoring fault injection."""
        with self._lock:
            forced = self._forced_write_failures > 0
            if forced:
                self._forced_write_failures -= 1
                self._write_failures += 1
        if forced:
            # Deterministic, real local failure: no file is created and the
            # caller retries the whole segment fetch under the normal rules.
            raise CacheWriteError("injected temp-file write failure")
        self._ensure_spool_dir()
        fd, path = tempfile.mkstemp(prefix="high-seg-", suffix=".ts.tmp",
                                    dir=self.spool_dir)
        written = 0
        try:
            view = memoryview(data)
            while written < len(view):
                chunk = os.write(fd, view[written:])
                if not chunk:
                    raise OSError("os.write returned 0")
                written += chunk
            os.fsync(fd)
        except OSError as exc:
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                os.unlink(path)
            except OSError:
                pass
            with self._lock:
                self._write_failures += 1
            raise CacheWriteError(
                f"failed to write spool file {path}: {exc}") from exc
        os.close(fd)
        with self._lock:
            self._disk_write_bytes += written
            self._disk_files_created += 1
        return path

    # -- commit / read / discard --------------------------------------------
    def put(self, index: int, data: bytes, *, generation: int,
            reserved: int = 0) -> CacheEntry:
        """Commit a fully fetched body and decide its storage tier.

        ``reserved`` is the RAM budget this fetch reserved up front (zero for
        a disk-only fetch). Placement is decided against the *current*
        budget, so concurrent fetches cannot exceed it. A body larger than
        the whole budget is spooled and still cached.
        """
        size = len(data)
        with self._lock:
            if generation != self._generation:
                # Late body from an older round: discard it entirely.
                self.release_reservation(reserved)
                raise StaleGeneration(index, generation)
            # Re-fetch (fault arm / retry): drop the previous body first.
            self._remove_locked(index)
            self.release_reservation(reserved)

            fits = size > 0 and self._mem_bytes + size <= self.memory_limit
            if fits:
                entry = CacheEntry(
                    index=index, size=size, tier=TIER_MEMORY,
                    memory=bytes(data), generation=generation)
                self._mem_bytes += size
            else:
                # Budget exhausted by concurrent fetches, or the single
                # segment is bigger than the entire budget: spool it.
                path = self._write_temp_file(data)
                entry = CacheEntry(
                    index=index, size=size, tier=TIER_DISK,
                    disk_path=path, generation=generation)
                self._spill_count += 1
            self._entries[index] = entry
            return entry

    def get_entry(self, index: int) -> CacheEntry | None:
        with self._lock:
            return self._entries.get(index)

    def read(self, index: int) -> bytes | None:
        with self._lock:
            entry = self._entries.get(index)
            if entry is None:
                return None
            if entry.tier == TIER_MEMORY:
                return entry.memory
            path = entry.disk_path
        # Disk I/O happens outside the lock; count the bytes actually read.
        assert path is not None
        with open(path, "rb") as fh:
            data = fh.read()
        with self._lock:
            self._disk_read_bytes += len(data)
        return data

    def remove(self, index: int) -> bool:
        with self._lock:
            return self._remove_locked(index)

    def _remove_locked(self, index: int) -> bool:
        entry = self._entries.pop(index, None)
        if entry is None:
            return False
        if entry.tier == TIER_MEMORY:
            self._mem_bytes = max(0, self._mem_bytes - entry.size)
        entry.cleanup()
        return True

    # -- round management ----------------------------------------------------
    def reset(self, generation: int) -> None:
        """Start a new round: release all bodies and bump the generation."""
        with self._lock:
            self._generation = int(generation)
            self._clear_locked()
            # Round-local I/O accounting restarts with the round. Cumulative
            # forced-failure injection is also disarmed by a reset.
            self._disk_write_bytes = 0
            self._disk_read_bytes = 0
            self._disk_files_created = 0
            self._spill_count = 0
            self._write_failures = 0
            self._forced_write_failures = 0

    def clear(self) -> None:
        """Release all memory bodies and unlink all temp files."""
        with self._lock:
            self._clear_locked()

    def _clear_locked(self) -> None:
        for entry in list(self._entries.values()):
            self._remove_locked(entry.index)
        self._entries.clear()
        self._mem_bytes = 0
        self._mem_reserved = 0

    def close(self) -> None:
        self.clear()
