#!/usr/bin/env python3
"""End-to-end acceptance for the bounded two-tier high-tier body cache.

Drives the SAME real HTTP stack as tools/http_scenario.py (origin + FastAPI)
but focuses on the new cache requirements:

  1. /api/state reports the memory cap, RAM/disk body occupancy and the
     actual temp-file read/write bytes;
  2. under a small memory budget the high playlist is still published and
     bodies spill to local temp files (a single over-budget segment still
     caches);
  3. segments downloaded through the edge are byte-identical to the origin
     samples, including spooled (disk) segments, and temp-file read bytes
     are accounted;
  4. an injected temp-file write failure makes the segment retry under the
     normal backoff/max-attempt rules while the other ready segments keep
     downloading;
  5. reset clears the round cache (RAM bodies + temp files + round counters)
     and a late in-flight body from the old round is discarded with its
     temp file (no leak).

The drill instance must be started with a small
DRILL_HIGH_CACHE_MEMORY_BYTES so spilling actually happens; tools/
verify_local_cache.py boots such a stack.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import http_scenario  # noqa: E402
from http_scenario import Client, Report, wait_for  # noqa: E402

REQUIRED_CACHE_FIELDS = (
    "memory_limit_bytes", "memory_body_bytes", "memory_reserved_inflight_bytes",
    "memory_used_bytes", "disk_body_bytes", "memory_entry_count",
    "disk_entry_count", "entry_count", "spool_dir",
    "temp_file_write_bytes", "temp_file_read_bytes", "temp_files_created",
    "spill_to_disk_count", "write_failures",
    "forced_write_failures_remaining", "segments",
)


def run(base_url: str, origin_url: str, media_dir: Path | None,
        report_path: Path, memory_limit: int) -> int:
    c = Client(base_url)
    o = Client(origin_url) if origin_url else None  # noqa: F841
    r = Report()
    metrics: dict = {}

    r.info(f"cache scenario target={base_url} media={media_dir} limit={memory_limit}")

    # ------------------------------------------------------------ 1 reset
    status, state = c.json("/api/reset", method="POST", body={})
    r.check("reset 200", status == 200, str(status))

    # state carries the full cache section with every required field
    state = wait_for(
        lambda: (lambda s: s if s["counters"]["high_distinct_segments_ready"] >= 3
                 else None)(c.json("/api/state")[1]),
        timeout=10, label="initial prefetch 0..2")
    cache = state["cache"]
    missing_fields = [f for f in REQUIRED_CACHE_FIELDS if f not in cache]
    r.check("/api/state exposes the full cache section", not missing_fields,
            f"missing={missing_fields}")
    r.check("cache memory_limit_bytes matches configuration",
            cache["memory_limit_bytes"] == memory_limit,
            f"got={cache.get('memory_limit_bytes')} want={memory_limit}")
    metrics["memory_limit_bytes"] = cache["memory_limit_bytes"]

    # ----------------------------------------------- 2 small-budget spilling
    # One high sample is ~600KB; with a small cap at most one body fits in
    # RAM and the rest must spill, yet the high tier still prefetches.
    r.check("high tier prefetched 0..2 under the small budget",
            set([0, 1, 2]).issubset(set(state["high_availability"]["ready"])),
            str(state["high_availability"]["ready"]))
    r.check("at least one body spilled to a temp file",
            cache["disk_entry_count"] >= 1 and cache["spill_to_disk_count"] >= 1,
            f"disk_entries={cache['disk_entry_count']} spills={cache['spill_to_disk_count']}")
    r.check("memory occupancy never exceeds the cap",
            cache["memory_body_bytes"] <= cache["memory_limit_bytes"]
            and cache["memory_used_bytes"] <= cache["memory_limit_bytes"],
            f"body={cache['memory_body_bytes']} used={cache['memory_used_bytes']} "
            f"limit={cache['memory_limit_bytes']}")
    r.check("temp-file write bytes equal the disk body occupancy",
            cache["temp_file_write_bytes"] == cache["disk_body_bytes"]
            and cache["temp_file_write_bytes"] > 0,
            f"write={cache['temp_file_write_bytes']} disk={cache['disk_body_bytes']}")
    r.check("spooled segments record tier=disk and a temp path",
            all(seg["tier"] == "disk" and seg["disk_path"]
                for seg in cache["segments"] if seg["tier"] == "disk"),
            json.dumps(cache["segments"], ensure_ascii=False))
    tiers = {seg["index"]: seg["tier"] for seg in cache["segments"]}
    metrics["tiers_after_prefetch"] = tiers

    # The high playlist is still published despite the tight memory.
    for _ in range(3):
        c.json("/api/low/advance", method="POST", body={"count": 1})
    state = wait_for(
        lambda: (lambda s: s if s["phase"] == "healthy" else None)(
            c.json("/api/state")[1]),
        timeout=8, label="healthy at edge=3 with spilled cache")
    r.check("high playlist still published (healthy) with disk-spilled bodies",
            state["phase"] == "healthy", state["phase"])
    status, high_pl = c.text("/hls/high.m3u8")
    r.check("high.m3u8 200 while bodies live on disk", status == 200, str(status))

    # ----------------------------------------------- 3 downloads + read bytes
    listed = http_scenario.playlist_indexes(high_pl)
    disk_before = c.json("/api/state")[1]["cache"]["temp_file_read_bytes"]
    all_ok = True
    detail = []
    disk_read_expected = 0
    for i in listed:
        sc, data = c.bytes(f"/hls/segments/high/seg_{i:03d}.ts")
        good = sc == 200 and data and data[0] == 0x47
        if media_dir is not None:
            sample = (media_dir / "high" / f"seg_{i:03d}.ts").read_bytes()
            good = good and data == sample
        all_ok &= good
        detail.append(f"{i}:{sc}/{len(data)}")
        if tiers.get(i) == "disk":
            disk_read_expected += len(data)
    r.check("all listed high segments download byte-identical (RAM + disk)",
            all_ok, "; ".join(detail))
    cache = c.json("/api/state")[1]["cache"]
    r.check("temp-file read bytes account for disk-tier downloads",
            cache["temp_file_read_bytes"] == disk_before + disk_read_expected
            and disk_read_expected > 0,
            f"read={cache['temp_file_read_bytes']} "
            f"expected_delta={disk_read_expected}")
    metrics["temp_file_read_bytes"] = cache["temp_file_read_bytes"]

    # ----------------------------------------------- 4 write-failure retry
    # Arm one forced spool write failure, then force a re-fetch of a ready
    # DISK-tier in-horizon segment via the retry endpoint. When the budget is
    # large enough to hold everything in RAM, fill it first by prefetched
    # bodies so the retried commit spills and the write fault is exercised.
    disk_targets = [i for i in listed if tiers.get(i) == "disk"]
    if disk_targets:
        target = disk_targets[0]
    else:
        # Everything currently sits in RAM; the retry releases its body first
        # and other ready bodies keep the budget occupied, so the re-fetch of
        # the last listed segment can no longer fit and must spill.
        target = listed[-1]
        r.info(f"no disk-tier segment yet; forcing spill via retry of seg{target}")
    status, arm = c.json("/api/cache/write-fault", method="POST", body={"count": 1})
    r.check("arm one cache write failure", status == 201
            and arm.get("forced_write_failures_remaining") == 1, str(arm))
    c.json("/api/high/retry", method="POST", body={"segment": target})
    # Wait until the backoff retry actually lands the body (status ready),
    # not merely until attempts incremented while still fetching.
    state = wait_for(
        lambda: (lambda s: s if next(
            x for x in s["high_segments"] if x["index"] == target)["status"] == "ready"
            and next(x for x in s["high_segments"]
                     if x["index"] == target)["attempts"] >= 2
            else None)(c.json("/api/state")[1]),
        timeout=12, label=f"seg{target} retried after write failure")
    seg = next(x for x in state["high_segments"] if x["index"] == target)
    r.check("write-failed segment retried and became ready again",
            seg["status"] == "ready" and seg["attempts"] >= 2,
            json.dumps(seg, ensure_ascii=False))
    r.check("the write failure really hit a temp-file write",
            state["counters"]["cache_write_failures"] >= 1
            and state["cache"]["write_failures"] >= 1,
            f"counter={state['counters']['cache_write_failures']} "
            f"cache={state['cache']['write_failures']}")
    # The other ready segments kept downloading throughout.
    others = [i for i in listed if i != target]
    others_ok = True
    for i in others:
        sc, data = c.bytes(f"/hls/segments/high/seg_{i:03d}.ts")
        others_ok &= sc == 200 and bool(data)
    r.check("other ready segments kept downloading during the write failure",
            others_ok, str(others))
    # Re-fetched body still byte-identical.
    sc, data = c.bytes(f"/hls/segments/high/seg_{target:03d}.ts")
    good = sc == 200 and media_dir is not None and data == (
        media_dir / "high" / f"seg_{target:03d}.ts").read_bytes()
    r.check("retried segment downloads byte-identical", good, f"status={sc}")
    metrics["cache_write_failures"] = state["counters"]["cache_write_failures"]

    # ----------------------------------------------- 5 reset clears the round
    cache_before = c.json("/api/state")[1]["cache"]
    status, _ = c.json("/api/reset", method="POST", body={})
    r.check("reset 200", status == 200)
    state = wait_for(
        lambda: (lambda s: s if s["counters"]["high_distinct_segments_ready"] >= 3
                 else None)(c.json("/api/state")[1]),
        timeout=10, label="re-prefetch after reset")
    cache = state["cache"]
    r.check("reset restarts round temp-file I/O counters",
            cache["temp_file_write_bytes"] > 0
            and cache["temp_files_created"] <= cache_before["temp_files_created"],
            f"created={cache['temp_files_created']} "
            f"before={cache_before['temp_files_created']}")
    r.check("reset leaves no stale entries and disarms write injection",
            cache["entry_count"] == 3
            and cache["forced_write_failures_remaining"] == 0
            and cache["write_failures"] == 0,
            json.dumps({k: cache[k] for k in
                        ("entry_count", "forced_write_failures_remaining",
                         "write_failures")}, ensure_ascii=False))
    r.check("memory occupancy still within the cap after re-prefetch",
            cache["memory_used_bytes"] <= cache["memory_limit_bytes"],
            f"used={cache['memory_used_bytes']} limit={cache['memory_limit_bytes']}")

    # ----------------------------------------------- 6 stale in-flight body
    # A long one-shot delay keeps a fetch in flight across a reset; the late
    # body must be discarded (stays pending, no temp-file leak).
    c.json("/api/faults", method="POST", body={
        "rendition": "high", "segment": 4, "kind": "delay",
        "delay_seconds": 5, "once": True})
    for _ in range(4):
        c.json("/api/low/advance", method="POST", body={"count": 1})
    wait_for(
        lambda: (lambda s: s if next(
            x for x in s["high_segments"] if x["index"] == 4)["status"] == "fetching"
            else None)(c.json("/api/state")[1]),
        timeout=5, label="seg4 fetch in flight")
    c.json("/api/reset", method="POST", body={})
    # Wait long enough for the 5s delayed response to arrive post-reset.
    time.sleep(6.0)
    state = c.json("/api/state")[1]
    seg4 = next(x for x in state["high_segments"] if x["index"] == 4)
    r.check("late in-flight body from the old round is discarded (seg4 pending)",
            seg4["status"] == "pending" and seg4["storage_tier"] is None,
            json.dumps(seg4, ensure_ascii=False))
    events = c.json("/api/events?limit=50")[1].get("events", [])
    r.check("a high_fetch_stale event records the discarded body",
            any(e.get("type") == "high_fetch_stale" and e.get("segment") == 4
                for e in events),
            str([e.get("type") for e in events]))
    # No leak: every temp file on disk belongs to a current-round disk entry;
    # the stale body never created an orphaned file (its put was rejected).
    spool_files = set(p.name for p in
                      Path(state["cache"]["spool_dir"]).glob("*.tmp"))
    entry_files = set(Path(seg["disk_path"]).name
                      for seg in state["cache"]["segments"]
                      if seg["tier"] == "disk" and seg["disk_path"])
    orphans = spool_files - entry_files
    r.check("no stale temp file leaked after the late body was discarded",
            not orphans and spool_files == entry_files,
            f"orphans={sorted(orphans)} spool={len(spool_files)} "
            f"entries={len(entry_files)}")

    report = {
        "base_url": base_url,
        "ran_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "memory_limit_bytes": memory_limit,
        "passed": r.failures == 0,
        "total_checks": len(r.checks),
        "failed_checks": r.failures,
        "metrics": metrics,
        "checks": r.checks,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8")
    print("\n" + "=" * 72)
    print(f"CACHE SCENARIO RESULT: {len(r.checks) - r.failures}/{len(r.checks)} checks passed")
    print(f"REPORT: {report_path}")
    print("=" * 72)
    return 1 if r.failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", default="http://127.0.0.1:18000")
    ap.add_argument("--origin-url", default="http://127.0.0.1:18081")
    ap.add_argument("--media-dir", default=str(REPO_ROOT / "media"))
    ap.add_argument("--memory-limit", type=int, default=100)
    ap.add_argument("--report", default=str(REPO_ROOT / "verify_tmp" / "cache_scenario.json"))
    args = ap.parse_args()
    media = Path(args.media_dir) if args.media_dir else None
    if media is not None and not (media / "manifest.json").is_file():
        media = None
    return run(args.base_url, args.origin_url, media, Path(args.report),
               args.memory_limit)


if __name__ == "__main__":
    raise SystemExit(main())
