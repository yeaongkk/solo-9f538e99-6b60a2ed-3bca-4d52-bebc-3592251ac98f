"""HLS drill core: the live-edge state machine and the high-tier ingester.

The engine is framework-free (stdlib only) so the exact same code runs under
FastAPI/uvicorn in Compose and under the stdlib end-to-end verification
harness.

Model
-----
* The low playlist edge advances one segment per ``advance()`` call (driven
  from /docs). Low always advances; its segments are proxied from the origin
  on demand.
* The high ingester eagerly fetches high segments from the real HTTP origin
  up to ``edge + prefetch_ahead``. Every origin GET is counted as one
  ``high_fetch_count`` (attempts, including retries and injected failures).
* The reference window is the low tier's latest ``WINDOW_SIZE`` segments.
  The high variant is ``healthy`` (and listed in the master) only when every
  high segment of that window is ``ready`` in the local store. Otherwise the
  high tier ``dropped`` (exits the master / high playlist returns 503).
* Recovery is recorded with a wall-clock timestamp and step when the window
  becomes complete again:
  - ``gap_filled``    : the missing segment was fetched (fault cleared /
                        delayed response arrived / explicit retry);
  - ``gap_aged_out``  : low advanced past the missing index, so the gap left
                        the latest-three window ("错过缺口").
"""
from __future__ import annotations

import json
import logging
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, Callable

from .cache import CacheWriteError, HighCache, StaleGeneration, TIER_DISK, TIER_MEMORY
from .media import (
    SEGMENT_COUNT,
    SEGMENT_DURATION,
    TS_SYNC,
    WINDOW_SIZE,
    window_indices,
)

logger = logging.getLogger("hlsdrill.engine")


class DrillError(RuntimeError):
    pass


class SegmentNotReady(DrillError):
    def __init__(self, rendition: str, index: int):
        super().__init__(f"{rendition} segment {index} is not ready")
        self.rendition = rendition
        self.index = index


def iso_now(epoch: float | None = None) -> str:
    ts = time.time() if epoch is None else epoch
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="milliseconds")


def http_request(url: str, *, method: str = "GET", body: dict | None = None,
                 timeout: float = 15.0) -> tuple[int, bytes]:
    """Minimal stdlib HTTP client. Returns (status, raw_bytes)."""
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"User-Agent": "hls-drill/1.0"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 (drill origin)
            return resp.status, resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read() if exc.fp else b""
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        # Transport-level failure (connection reset / timeout) is represented
        # as status 0 so callers count it as a read failure.
        logger.warning("HTTP %s %s failed: %s", method, url, exc)
        return 0, str(exc).encode("utf-8")


class SegmentState:
    __slots__ = (
        "index", "status", "attempts", "size", "last_error",
        "fetched_at", "next_retry_at", "storage_tier",
    )

    def __init__(self, index: int):
        self.index = index
        # pending -> fetching -> ready | failed (terminal until requeue)
        self.status = "pending"
        self.attempts = 0
        self.size = 0
        self.last_error: str | None = None
        self.fetched_at: str | None = None
        self.next_retry_at: float = 0.0
        # Where the retained body lives once ready: "memory" | "disk" | None.
        self.storage_tier: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "status": self.status,
            "attempts": self.attempts,
            "size": self.size,
            "storage_tier": self.storage_tier,
            "last_error": self.last_error,
            "fetched_at": self.fetched_at,
        }


class Drill:
    def __init__(
        self,
        origin_base_url: str,
        *,
        segment_count: int = SEGMENT_COUNT,
        segment_duration: float = SEGMENT_DURATION,
        window_size: int = WINDOW_SIZE,
        prefetch_ahead: int = 2,
        poll_interval: float = 0.1,
        max_attempts: int = 3,
        fetch_timeout: float = 15.0,
        event_limit: int = 300,
        memory_limit_bytes: int = 2_000_000,
        spool_dir: str = "/tmp/hls-drill-spool",
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.origin_base = origin_base_url.rstrip("/")
        self.segment_count = segment_count
        self.segment_duration = segment_duration
        self.window_size = window_size
        self.prefetch_ahead = prefetch_ahead
        self.poll_interval = poll_interval
        self.max_attempts = max_attempts
        self.fetch_timeout = fetch_timeout
        self.clock = clock

        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="high-fetch")
        self._poller: threading.Thread | None = None

        self.generation = 0
        self.started_at = self.clock()
        self.edge = 0
        # idle | healthy | dropped
        self.phase = "idle"

        self.high: list[SegmentState] = [SegmentState(i) for i in range(segment_count)]
        # High-tier TS bodies: in-memory up to memory_limit_bytes, otherwise
        # spooled to local temp files (still cached even when over budget).
        self.cache = HighCache(memory_limit_bytes, spool_dir, clock=clock)

        # Headline counters -------------------------------------------------
        self.high_fetch_count = 0       # actual origin GET attempts (high ingestion)
        self.high_fetch_success = 0
        self.high_fetch_failure = 0
        self.low_proxy_requests = 0     # low segment GETs performed for HLS clients
        self.high_client_serves = 0     # high segments served from the edge store
        self.cache_write_failures = 0   # spool write failures that forced a retry

        # Drop / recovery bookkeeping --------------------------------------
        self.drop_count = 0
        self.dropped_at: str | None = None
        self._drop_epoch: float | None = None
        self._drop_window: tuple[int, int] | None = None
        self._drop_missing: set[int] = set()
        self.recovered_at: str | None = None
        self.recovery: dict[str, Any] | None = None

        self.faults: dict[str, dict] = {}
        self.events: deque[dict] = deque(maxlen=event_limit)
        self._event_seq = 0

        self._event("drill_init", "drill initialized",
                    origin=self.origin_base, prefetch_ahead=prefetch_ahead,
                    max_attempts=max_attempts,
                    memory_limit_bytes=memory_limit_bytes, spool_dir=spool_dir)

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> None:
        if self._poller is None:
            self._stop.clear()
            self._poller = threading.Thread(target=self._poll_loop, name="high-poller",
                                            daemon=True)
            self._poller.start()
            self._event("drill_start", "high-tier prefetcher started")

    def close(self) -> None:
        self._stop.set()
        if self._poller is not None:
            self._poller.join(timeout=2.0)
        self._pool.shutdown(wait=False, cancel_futures=True)
        self.cache.close()

    # -- events -------------------------------------------------------------
    def _event(self, kind: str, message: str, **data: Any) -> dict:
        with self._lock:
            self._event_seq += 1
            ev = {
                "seq": self._event_seq,
                "ts": iso_now(self.clock()),
                "epoch": self.clock(),
                "type": kind,
                "message": message,
                **data,
            }
            self.events.append(ev)
        logger.info("%s %s %s", kind, message, data)
        return ev

    def list_events(self, limit: int = 100) -> list[dict]:
        with self._lock:
            items = list(self.events)
        return items[-limit:]

    # -- origin admin -------------------------------------------------------
    def _admin(self, method: str, path: str, body: dict | None = None) -> dict:
        status, raw = http_request(
            f"{self.origin_base}{path}", method=method, body=body, timeout=10.0
        )
        if status < 200 or status >= 300:
            raise DrillError(f"origin admin {method} {path} failed: HTTP {status} {raw[:200]!r}")
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError as exc:
            raise DrillError(f"origin admin returned bad JSON: {exc}") from exc

    def origin_stats(self) -> dict:
        return self._admin("GET", "/admin/stats")

    def sync_faults(self) -> list[dict]:
        """Pull the authoritative active rule list from the origin (one-shot
        delay rules disappear there after their first hit)."""
        data = self._admin("GET", "/admin/faults")
        rules = data.get("rules", []) if isinstance(data, dict) else []
        with self._lock:
            self.faults = {r["id"]: r for r in rules if isinstance(r, dict)}
        return rules

    # -- fault control (mirrored to the origin) -----------------------------
    @staticmethod
    def _resolve_segment(payload: dict, duration: float, count: int) -> int:
        segment = payload.get("segment")
        if segment is None:
            t = payload.get("segment_time")
            if t is None:
                raise DrillError("either 'segment' or 'segment_time' is required")
            segment = int(round(float(t) / duration))
        segment = int(segment)
        if not (0 <= segment < count):
            raise DrillError(f"segment must be in [0, {count - 1}]")
        return segment

    def arm_fault(self, payload: dict) -> dict:
        segment = self._resolve_segment(payload, self.segment_duration, self.segment_count)
        body = dict(payload)
        body["segment"] = segment
        result = self._admin("POST", "/admin/faults", body)
        rule = result["rule"]
        with self._lock:
            self.faults[rule["id"]] = rule
            # Re-ingest the target so the newly armed fault is exercised on the
            # next fetch (discard any previously cached bytes for that index).
            st = self.high[segment]
            st.status = "pending"
            st.attempts = 0
            st.last_error = None
            st.next_retry_at = 0.0
            st.storage_tier = None
            self.cache.remove(segment)
        self._event("fault_armed",
                    f"fault {rule['id']} armed on high seg {segment}: "
                    f"{rule['kind']} (delay={rule['delay_seconds']}s once={rule['once']})",
                    fault=rule)
        self.evaluate(trigger="fault_arm")
        self._schedule()  # act immediately instead of waiting for the poll tick
        return rule

    def remove_fault(self, fid: str) -> dict:
        result = self._admin("DELETE", f"/admin/faults/{fid}")
        with self._lock:
            rule = self.faults.pop(fid, None)
        if rule is not None:
            self._requeue_segment(rule["segment"])
        self._event("fault_removed", f"fault {fid} removed", removed=result.get("removed"))
        self.evaluate(trigger="fault_clear")
        self._schedule()
        return result

    def clear_faults(self) -> dict:
        result = self._admin("POST", "/admin/faults/clear")
        with self._lock:
            self.faults.clear()
            for st in self.high:
                if st.status in ("pending", "failed"):
                    st.status = "pending"
                    st.attempts = 0
                    st.last_error = None
                    st.next_retry_at = 0.0
        self._event("faults_cleared", "all faults cleared; high gaps requeued")
        self.evaluate(trigger="fault_clear")
        self._schedule()
        return result

    def retry(self, segment: int | None = None) -> dict:
        if segment is not None:
            if not (0 <= segment < self.segment_count):
                raise DrillError("segment out of range")
            self._requeue_segment(segment)
            targets = [segment]
        else:
            targets = []
            with self._lock:
                for st in self.high:
                    if st.status != "ready":
                        st.status = "pending"
                        st.attempts = 0
                        st.last_error = None
                        st.next_retry_at = 0.0
                        targets.append(st.index)
        self._event("high_retry", f"manual high retry for {targets or 'all missing'}",
                    segments=targets)
        self.evaluate(trigger="retry")
        self._schedule()
        return {"requeued": targets}

    def _requeue_segment(self, index: int) -> None:
        with self._lock:
            st = self.high[index]
            st.status = "pending"
            st.attempts = 0
            st.last_error = None
            st.next_retry_at = 0.0

    # -- local spool write-failure injection (verification hook) ------------
    def arm_cache_write_failures(self, count: int) -> dict:
        """Force the next ``count`` temp-file writes to fail locally.

        This exercises the "disk write failure -> retry under the original
        fetch rules" path without needing root or a broken mount.
        """
        result = self.cache.arm_write_failures(count)
        self._event("cache_write_fault_armed",
                    f"armed {count} forced spool write failure(s)",
                    **result)
        return result

    def cache_write_fault_status(self) -> dict:
        snap = self.cache.snapshot()
        return {
            "forced_write_failures_remaining":
                snap["forced_write_failures_remaining"],
            "write_failures": snap["write_failures"],
        }

    # -- low-edge progression ----------------------------------------------
    def advance(self, count: int = 1) -> dict:
        count = max(1, int(count))
        with self._lock:
            before = self.edge
            self.edge = min(self.segment_count, self.edge + count)
            moved = self.edge - before
        if moved == 0:
            self._event("advance_clamped",
                        f"advance requested but edge already at end ({self.edge})")
        else:
            self._event("low_advance",
                        f"low edge advanced {before} -> {self.edge} (+{moved})",
                        edge=self.edge, moved=moved)
        self.evaluate(trigger="advance")
        self._schedule()  # immediately extend the prefetch horizon to the new edge
        return self.state_dict()

    def reset(self) -> dict:
        try:
            self._admin("POST", "/admin/faults/clear")
        except DrillError as exc:
            logger.warning("reset: origin clear failed: %s", exc)
        with self._lock:
            self.generation += 1
            new_generation = self.generation
            self.started_at = self.clock()
            self.edge = 0
            self.phase = "idle"
            self.high_fetch_count = 0
            self.high_fetch_success = 0
            self.high_fetch_failure = 0
            self.low_proxy_requests = 0
            self.high_client_serves = 0
            self.cache_write_failures = 0
            self.drop_count = 0
            self.dropped_at = None
            self._drop_epoch = None
            self._drop_window = None
            self._drop_missing.clear()
            self.recovered_at = None
            self.recovery = None
            self.faults.clear()
            # Clear THIS round's cache: release RAM bodies and unlink every
            # temp file. The new generation makes late in-flight bodies from
            # the old round get discarded (together with their temp files).
            self.cache.reset(new_generation)
            self.events.clear()
            self._event_seq = 0
            for st in self.high:
                st.status = "pending"
                st.attempts = 0
                st.size = 0
                st.last_error = None
                st.fetched_at = None
                st.next_retry_at = 0.0
                st.storage_tier = None
        self._event("reset", "drill reset to initial state")
        snapshot = self.state_dict()
        # Kick eager prefetch only AFTER the zeroed snapshot is taken so the
        # reset response reports the fresh counters.
        self._schedule()
        return snapshot

    # -- window evaluation / drop & recovery --------------------------------
    def current_window(self) -> tuple[int, int]:
        return window_indices(self.edge, self.window_size)

    def evaluate(self, *, trigger: str | None = None,
                 filled_index: int | None = None) -> dict:
        with self._lock:
            start, end = self.current_window()
            indices = list(range(start, end)) if end > start else []
            missing = [i for i in indices if self.high[i].status != "ready"]
            new_phase = "idle" if self.edge <= 0 else ("healthy" if not missing else "dropped")
            prev = self.phase

            if new_phase == "dropped" and prev != "dropped":
                self.phase = "dropped"
                self.drop_count += 1
                self.dropped_at = iso_now(self.clock())
                self._drop_epoch = self.clock()
                self._drop_window = (start, end)
                self._drop_missing = set(missing)
                # Recovery fields describe the CURRENT drop episode; clear the
                # previous episode so /api/state is unambiguous while dropped.
                self.recovered_at = None
                self.recovery = None
                self._event(
                    "high_dropped",
                    f"high tier EXITED master at edge={self.edge}; "
                    f"window=[{start},{end}) missing={missing}",
                    edge=self.edge, window=[start, end], missing=missing,
                    dropped_at=self.dropped_at,
                )
            elif new_phase == "dropped":
                # Window shifted while still incomplete; refresh the gap set.
                self._drop_window = (start, end)
                self._drop_missing = set(missing)
                self.phase = "dropped"
            elif new_phase == "healthy" and prev == "dropped":
                assert self._drop_epoch is not None
                now_epoch = self.clock()
                if trigger == "advance":
                    aged_out = all(m < start for m in self._drop_missing)
                    reason = "gap_aged_out" if aged_out else "gap_filled"
                else:
                    reason = "gap_filled"
                self.phase = "healthy"
                self.recovered_at = iso_now(now_epoch)
                self.recovery = {
                    "recovered_at": self.recovered_at,
                    "recovery_epoch": now_epoch,
                    "recovery_step": self.edge,
                    "reason": reason,
                    "trigger": trigger,
                    "filled_index": filled_index,
                    "window": [start, end],
                    "drop_started_at": self.dropped_at,
                    "drop_duration_s": round(now_epoch - self._drop_epoch, 3),
                    "drop_missing_at_drop": sorted(self._drop_missing),
                }
                self._event(
                    "high_recovered",
                    f"high tier RECOVERED at edge={self.edge} via {reason} "
                    f"(trigger={trigger}, filled={filled_index}); "
                    f"recovery at {self.recovered_at}",
                    **self.recovery,
                )
            elif new_phase == "healthy":
                self.phase = "healthy"
            else:
                self.phase = "idle"
        return self.state_dict()

    # -- high-tier eager fetcher --------------------------------------------
    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._schedule()
            except Exception:  # noqa: BLE001 - poller must survive
                logger.exception("high poll schedule failed")
            self._stop.wait(self.poll_interval)

    def _schedule(self) -> None:
        with self._lock:
            gen = self.generation
            edge = self.edge
            horizon = min(self.segment_count - 1, edge + self.prefetch_ahead)
            now = self.clock()
            # Claim all due segments first, then split the currently free RAM
            # budget fairly among them. Concurrent prefetches therefore share
            # the memory cap; a fetch that cannot get a reservation still runs
            # and lands straight on a temp file.
            claimed: list[SegmentState] = []
            for i in range(0, horizon + 1):
                st = self.high[i]
                if st.status in ("ready", "fetching"):
                    continue
                if st.status == "failed" and st.attempts >= self.max_attempts:
                    continue
                if st.next_retry_at and now < st.next_retry_at:
                    continue
                st.status = "fetching"  # claim
                claimed.append(st)
            free = self.cache.memory_available()
            total_estimate = sum(self._segment_estimate(st.index) for st in claimed)
            due: list[tuple[int, int]] = []
            for st in claimed:
                want = self._segment_estimate(st.index)
                if total_estimate > 0 and want <= free:
                    share = min(want, max(1, free * want // total_estimate))
                    reserved = share if self.cache.reserve_memory(share) else 0
                else:
                    reserved = 0
                due.append((st.index, reserved))
        for i, reserved in due:
            self._pool.submit(self._fetch_high, i, gen, reserved)

    def _segment_estimate(self, index: int) -> int:
        """Best-known size estimate for a high segment's RAM reservation."""
        st = self.high[index]
        if st.size > 0:
            return st.size
        # All generated high samples share one padded size; use the largest
        # already-known ready segment as a conservative estimate.
        known = [s.size for s in self.high if s.size > 0]
        return max(known) if known else 600_000

    def _fetch_high(self, index: int, generation: int, reserved: int = 0) -> None:
        try:
            self._fetch_one(index, generation, reserved)
        except Exception as exc:  # noqa: BLE001 - never kill worker
            logger.exception("high fetch %s crashed: %s", index, exc)
            self.cache.release_reservation(reserved)
            with self._lock:
                if generation == self.generation and self.high[index].status == "fetching":
                    st = self.high[index]
                    st.status = "failed" if st.attempts >= self.max_attempts else "pending"
                    st.last_error = f"worker crash: {exc}"[:300]
            self.evaluate(trigger="fetch")

    def _fetch_one(self, index: int, generation: int, reserved: int = 0) -> None:
        url = f"{self.origin_base}/high/seg_{index:03d}.ts"
        with self._lock:
            if generation != self.generation:
                self.cache.release_reservation(reserved)
                return
            st = self.high[index]
            st.attempts += 1
            self.high_fetch_count += 1
            attempt = st.attempts
        self._event("high_fetch_start",
                    f"GET high/seg_{index:03d}.ts (attempt {attempt})",
                    segment=index, attempt=attempt, url=url,
                    planned_tier=TIER_MEMORY if reserved > 0 else TIER_DISK)
        t0 = time.monotonic()
        status, raw = http_request(url, timeout=self.fetch_timeout)
        elapsed_ms = round((time.monotonic() - t0) * 1000, 1)

        if status == 200 and raw and raw[0] == TS_SYNC and len(raw) % 188 == 0:
            try:
                # The body is fully received; commit it to the two-tier cache.
                # Placement (RAM vs temp file) is decided here against the
                # current shared budget; an over-budget segment still caches.
                entry = self.cache.put(
                    index, raw, generation=generation, reserved=reserved)
            except StaleGeneration:
                # Reset happened while the GET was in flight: the late body is
                # discarded (its temp file, if any, is unlinked inside put).
                self._event("high_fetch_stale",
                            f"high seg {index} body arrived after reset; discarded",
                            segment=index, generation=generation)
                return
            except CacheWriteError as exc:
                # Disk write failed: no body is retained. Apply the ORIGINAL
                # retry rules (backoff / max attempts); other segments keep
                # downloading independently on the worker pool.
                self.cache.release_reservation(reserved)
                self._handle_fetch_failure(
                    index, generation, attempt, f"cache write failed: {exc}",
                    elapsed_ms, write_failure=True)
                return
            with self._lock:
                if generation != self.generation:
                    # Reset between cache commit and state update: drop the
                    # just-committed body (temp file included) and bail out.
                    self.cache.remove(index)
                    return
                st = self.high[index]
                st.status = "ready"
                st.size = entry.size
                st.storage_tier = entry.tier
                st.last_error = None
                st.fetched_at = iso_now(self.clock())
                st.next_retry_at = 0.0
                self.high_fetch_success += 1
            self._event("high_fetch_ok",
                        f"high seg {index} fetched: {entry.size} bytes in {elapsed_ms}ms "
                        f"(attempt {attempt}, tier={entry.tier})",
                        segment=index, attempt=attempt, bytes=entry.size,
                        elapsed_ms=elapsed_ms, tier=entry.tier)
            self.evaluate(trigger="fetch", filled_index=index)
            return

        # HTTP/transport failure or malformed TS: release any RAM reservation
        # and fall back to the normal retry rules.
        self.cache.release_reservation(reserved)
        err = f"HTTP {status}" if status != 200 else "bad TS payload"
        detail = raw[:160].decode("utf-8", "replace") if raw else ""
        self._handle_fetch_failure(index, generation, attempt,
                                   f"{err}: {detail}", elapsed_ms)

    def _handle_fetch_failure(self, index: int, generation: int, attempt: int,
                              error: str, elapsed_ms: float, *,
                              write_failure: bool = False) -> None:
        with self._lock:
            if generation != self.generation:
                return
            st = self.high[index]
            st.last_error = error[:300]
            self.high_fetch_failure += 1
            if write_failure:
                self.cache_write_failures += 1
            if st.attempts >= self.max_attempts:
                st.status = "failed"
                st.storage_tier = None
                self._event("high_fetch_failed_terminal",
                            f"high seg {index} failed permanently after {st.attempts} attempts: {st.last_error}",
                            segment=index, attempts=st.attempts, error=st.last_error,
                            elapsed_ms=elapsed_ms, write_failure=write_failure)
            else:
                st.status = "pending"
                st.storage_tier = None
                backoff = min(2.0, 0.25 * (2 ** (st.attempts - 1)))
                st.next_retry_at = self.clock() + backoff
                kind = "spool write failure" if write_failure else "fetch failure"
                self._event("high_fetch_retry",
                            f"high seg {index} attempt {attempt} failed ({kind}); "
                            f"retry in {backoff:.2f}s",
                            segment=index, attempt=attempt, error=st.last_error,
                            next_retry_in_s=backoff, elapsed_ms=elapsed_ms,
                            write_failure=write_failure)
        self.evaluate(trigger="fetch")

    # -- segment delivery to HLS clients ------------------------------------
    def serve_low(self, index: int) -> bytes:
        if not (0 <= index < self.segment_count):
            raise DrillError("segment out of range")
        status, raw = http_request(
            f"{self.origin_base}/low/seg_{index:03d}.ts", timeout=20.0
        )
        if status != 200 or not raw:
            raise DrillError(f"low segment {index} origin fetch failed: HTTP {status}")
        with self._lock:
            self.low_proxy_requests += 1
        return raw

    def serve_high(self, index: int) -> bytes:
        if not (0 <= index < self.segment_count):
            raise DrillError("segment out of range")
        with self._lock:
            st = self.high[index]
            entry = self.cache.get_entry(index)
            ready = st.status == "ready" and entry is not None
            if ready:
                self.high_client_serves += 1
        if not ready:
            raise SegmentNotReady("high", index)
        # The body is read from the retained location: RAM directly, or the
        # local temp file for spooled (over-budget) segments. Disk reads are
        # counted by the cache as actual temp-file read bytes.
        data = self.cache.read(index)
        if data is None:
            raise SegmentNotReady("high", index)
        return data

    # -- state snapshot ------------------------------------------------------
    def state_dict(self) -> dict[str, Any]:
        with self._lock:
            start, end = self.current_window()
            now_epoch = self.clock()
            ready = [st.index for st in self.high if st.status == "ready"]
            missing = [i for i in range(start, end)
                       if self.high[i].status != "ready"]
            pending = [st.index for st in self.high if st.status == "pending"]
            fetching = [st.index for st in self.high if st.status == "fetching"]
            failed = [st.index for st in self.high if st.status == "failed"]
            return {
                "service": "hls-high-late-drill",
                "origin_base": self.origin_base,
                "started_at": iso_now(self.started_at),
                "now": iso_now(now_epoch),
                "uptime_s": round(now_epoch - self.started_at, 3),
                "edge": self.edge,
                "segment_count": self.segment_count,
                "segment_duration_s": self.segment_duration,
                "window_size": self.window_size,
                "window": {
                    "start_index": start,
                    "end_index_exclusive": end,
                    "indices": list(range(start, end)),
                    "start_time_s": round(start * self.segment_duration, 3),
                    "end_time_s": round(end * self.segment_duration, 3),
                },
                "phase": self.phase,
                "high_status": self.phase,  # explicit alias for the drill narrative
                "high_fetch_count": self.high_fetch_count,
                "recovered_at": self.recovered_at,
                "recovery": self.recovery,
                "drop": {
                    "count": self.drop_count,
                    "dropped_at": self.dropped_at,
                    "window": list(self._drop_window) if self._drop_window else None,
                    "missing_at_drop": sorted(self._drop_missing),
                },
                "counters": {
                    "high_fetch_count": self.high_fetch_count,
                    "high_fetch_success": self.high_fetch_success,
                    "high_fetch_failure": self.high_fetch_failure,
                    "high_distinct_segments_ready": len(ready),
                    "low_proxy_requests": self.low_proxy_requests,
                    "high_client_serves": self.high_client_serves,
                    "cache_write_failures": self.cache_write_failures,
                },
                # Two-tier body cache: RAM budget, disk spill and actual
                # temp-file read/write bytes.
                "cache": self.cache.snapshot(),
                "high_availability": {
                    "ready": ready,
                    "window_missing": missing,
                    "pending": pending,
                    "fetching": fetching,
                    "failed": failed,
                },
                "high_segments": [st.as_dict() for st in self.high],
                "faults": list(self.faults.values()),
                "playlists": {
                    "master": "/hls/master.m3u8",
                    "low": "/hls/low.m3u8",
                    "high": "/hls/high.m3u8",
                },
            }
