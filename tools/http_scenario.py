#!/usr/bin/env python3
"""End-to-end acceptance scenario for the HLS drill over real HTTP.

Works against ANY running instance — the Docker Compose stack or a locally
spawned uvicorn:

    python3 tools/http_scenario.py \
        --base-url http://localhost:8000 \
        --origin-url http://localhost:8081 \
        --media-dir ./media

The script drives the exact /docs control surface (same JSON endpoints the
Swagger UI calls), then verifies:

  * /docs, /console, /openapi.json and /healthz are served;
  * high tier prefetches ahead of the low edge;
  * master/low/high playlists share one window and every listed TS is
    downloadable byte-for-byte equal to the origin samples;
  * injected error on a high segment makes the high tier EXIT the master
    (master drops the high line; high.m3u8 -> 503);
  * clearing the fault fills the gap and recovers (gap_filled) with a
    recovery timestamp and step;
  * a persistent error that is never cleared is eventually skipped when low
    advances past the gap (gap_aged_out) and the high tier recovers;
  * an injected delay really delays the origin GET (event timing proof) and
    the late segment arrives and restores the window.

Exits non-zero if any check fails. Writes a JSON report next to the script's
working directory (or --report).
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
sys.path.insert(0, str(REPO_ROOT))
from app.playlists import parse_media_window  # noqa: E402

OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def request(self, path: str, *, method: str = "GET", body: dict | None = None,
                raw: bool = False) -> tuple[int, str | bytes]:
        url = path if path.startswith("http") else f"{self.base}{path}"
        data = None
        headers = {"User-Agent": "hls-drill-verify/1.0"}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with OPENER.open(req, timeout=30) as resp:
                payload = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            status = exc.code
        except (urllib.error.URLError, OSError) as exc:
            return 0, str(exc)
        if raw:
            return status, payload
        return status, payload.decode("utf-8", "replace")

    def json(self, path: str, **kw) -> tuple[int, dict]:
        status, text = self.request(path, **kw)
        try:
            return status, json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return status, {"_raw": text}

    def text(self, path: str, **kw) -> tuple[int, str]:
        status, text = self.request(path, **kw)
        return status, text if isinstance(text, str) else text.decode("utf-8", "replace")

    def bytes(self, path: str) -> tuple[int, bytes]:
        status, data = self.request(path, raw=True)
        return status, data if isinstance(data, bytes) else str(data).encode()


class Report:
    def __init__(self):
        self.checks: list[dict] = []
        self.failures = 0

    def check(self, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail and not ok else ""))
        if not ok:
            self.failures += 1
        return bool(ok)

    def info(self, msg: str) -> None:
        print(f"[INFO] {msg}")


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.15,
             label: str = "condition"):
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        try:
            last = predicate()
            if last:
                return last
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {label}; last={last!r}")


def playlist_indexes(text: str) -> list[int]:
    parsed = parse_media_window(text)
    return [int(u.split("seg_")[1].split(".")[0]) for u in parsed["uris"]]


def wait_ready(c: "Client", indices: list[int], timeout: float = 8.0):
    """Wait until the given high segments are cached/ready in the drill."""
    return wait_for(
        lambda: set(indices).issubset(
            set(c.json("/api/state")[1]["high_availability"]["ready"])),
        timeout=timeout, label=f"high segments {indices} ready")


def run(base_url: str, origin_url: str, media_dir: Path | None, report_path: Path) -> int:
    c = Client(base_url)
    o = Client(origin_url) if origin_url else None
    r = Report()
    metrics: dict = {}

    # ------------------------------------------------------------------ 0
    r.info(f"target drill={base_url} origin={origin_url} media={media_dir}")
    status, health = c.json("/healthz")
    r.check("GET /healthz 200", status == 200 and health.get("ok") is True, f"{status} {health}")

    status, docs = c.text("/docs")
    r.check("GET /docs serves Swagger UI", status == 200 and ("swagger" in docs.lower()),
            f"status={status} len={len(docs)}")
    r.check("/docs uses vendored LOCAL Swagger assets (no CDN dependency)",
            "/static/swagger/swagger-ui-bundle.js" in docs
            and "/static/swagger/swagger-ui.css" in docs
            and "cdn.jsdelivr.net" not in docs,
            "custom /docs did not reference the vendored asset URLs")
    for asset, min_bytes in (
        ("/static/swagger/swagger-ui-bundle.js", 100_000),
        ("/static/swagger/swagger-ui.css", 10_000),
        ("/static/swagger/favicon-32x32.png", 100),
    ):
        sc, data = c.bytes(asset)
        r.check(f"vendored Swagger asset {asset} downloadable",
                sc == 200 and len(data) >= min_bytes,
                f"status={sc} bytes={len(data)} min={min_bytes}")
    status, console = c.text("/console")
    r.check("GET /console serves control panel", status == 200 and "推进低档" in console,
            f"status={status}")
    status, spec = c.json("/openapi.json")
    required_paths = ["/api/low/advance", "/api/faults", "/api/state",
                      "/hls/master.m3u8", "/hls/low.m3u8", "/hls/high.m3u8",
                      "/api/reset", "/api/events"]
    missing = [p for p in required_paths if p not in spec.get("paths", {})]
    r.check("OpenAPI exposes all drill routes", status == 200 and not missing,
            f"missing={missing}")

    # ------------------------------------------------------------- 1 reset
    status, reset_state = c.json("/api/reset", method="POST", body={})
    r.check("reset -> edge=0 phase=idle counters=0 (reset response)",
            status == 200 and reset_state["edge"] == 0
            and reset_state["phase"] == "idle"
            and reset_state["counters"]["high_fetch_count"] == 0
            and reset_state["counters"]["high_distinct_segments_ready"] == 0,
            f"status={status} edge={reset_state.get('edge')} "
            f"phase={reset_state.get('phase')} counts={reset_state.get('counters')}")
    state = reset_state

    # High tier prefetches indices 0..prefetch_ahead (default 2) before any advance.
    state = wait_for(
        lambda: (lambda s: s if s["counters"]["high_distinct_segments_ready"] >= 3 else None)(
            c.json("/api/state")[1]),
        timeout=8, label="initial high prefetch of 0..2")
    r.check("high tier prefetches seg 0-2 ahead of low edge",
            set([0, 1, 2]).issubset(set(state["high_availability"]["ready"])),
            f"ready={state['high_availability']['ready']}")
    r.check("high_fetch_count counts real origin GETs (>=3)",
            state["counters"]["high_fetch_count"] >= 3,
            f"count={state['counters']['high_fetch_count']}")
    metrics["prefetch_fetch_count"] = state["counters"]["high_fetch_count"]

    status, master0 = c.text("/hls/master.m3u8")
    r.check("idle master lists only the low variant",
            status == 200 and "low.m3u8" in master0 and "high.m3u8" not in master0,
            master0[:200])

    # ------------------------------------------------------- 2 first window
    for expected_edge in (1, 2, 3):
        status, st = c.json("/api/low/advance", method="POST", body={"count": 1})
        r.check(f"advance +1 -> edge={expected_edge}",
                status == 200 and st["edge"] == expected_edge, f"status={status} edge={st.get('edge')}")
    state = c.json("/api/state")[1]
    r.check("edge=3 -> phase healthy window=[0,3)",
            state["phase"] == "healthy"
            and state["window"]["start_index"] == 0
            and state["window"]["end_index_exclusive"] == 3,
            f"phase={state['phase']} window={state['window']}")

    status, master = c.text("/hls/master.m3u8")
    r.check("healthy master lists BOTH variants",
            status == 200 and "low.m3u8" in master and "high.m3u8" in master
            and master.count("#EXT-X-STREAM-INF") == 2,
            master)

    status, low_pl = c.text("/hls/low.m3u8")
    status_h, high_pl = c.text("/hls/high.m3u8")
    r.check("both variant playlists 200", status == 200 and status_h == 200,
            f"low={status} high={status_h}")
    low_idx = playlist_indexes(low_pl)
    high_idx = playlist_indexes(high_pl)
    low_parsed = parse_media_window(low_pl)
    high_parsed = parse_media_window(high_pl)
    r.check("two tiers expose the SAME window indices [0,1,2]",
            low_idx == high_idx == [0, 1, 2], f"low={low_idx} high={high_idx}")
    r.check("window metadata consistent (sequence=0, same PDT, 2s EXTINF)",
            low_parsed["sequence"] == high_parsed["sequence"] == 0
            and low_parsed["pdt"] == high_parsed["pdt"]
            and all(abs(d - 2.0) < 1e-6 for d in low_parsed["durations"] + high_parsed["durations"]),
            f"low={low_parsed} high={high_parsed}")

    # Every listed segment downloads and matches the origin sample bytes.
    listed = [("low", i) for i in low_idx] + [("high", i) for i in high_idx]
    all_bytes_ok = True
    detail = []
    for rend, i in listed:
        st_code, data = c.bytes(f"/hls/segments/{rend}/seg_{i:03d}.ts")
        ok = st_code == 200 and len(data) > 188 and data[0] == 0x47
        if media_dir is not None:
            sample = (media_dir / rend / f"seg_{i:03d}.ts").read_bytes()
            ok = ok and data == sample
            detail.append(f"{rend}{i}:{len(data)}/{len(sample)}")
        all_bytes_ok &= ok
    r.check(f"all {len(listed)} listed segments downloadable (byte-identical to origin)",
            all_bytes_ok, "; ".join(detail[:8]))

    # --------------------------------------------- 3 error fault -> drop/fill
    status, res = c.json("/api/faults", method="POST", body={
        "rendition": "high", "segment": 4, "kind": "error",
        "note": "verify: injected 500 on high seg 4"})
    r.check("arm error fault on high seg 4", status == 201 and res.get("rule", {}).get("id"),
            f"status={status} {res}")
    fault_id = res["rule"]["id"]

    # edge 4 window [1,4) does not contain seg 4 -> once the prefetcher has
    # caught up on 1-3 the phase stays healthy (the faulted seg4 is outside).
    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 4
    wait_ready(c, [1, 2, 3])
    state = c.json("/api/state")[1]
    r.check("edge=4 window [1,4) excludes faulted seg4 -> still healthy",
            state["phase"] == "healthy" and state["window"]["indices"] == [1, 2, 3]
            and 4 not in state["window"]["indices"],
            f"phase={state['phase']} window={state['window']['indices']} missing={state['high_availability']['window_missing']}")

    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 5
    state = wait_for(
        lambda: (lambda s: s if s["phase"] == "dropped" and 4 in s["high_availability"]["window_missing"] else None)(
            c.json("/api/state")[1]),
        timeout=5, label="drop at edge 5 due to missing seg4")
    r.check("edge=5 window [2,5) includes seg4 -> HIGH DROPPED",
            state["phase"] == "dropped" and state["window"]["indices"] == [2, 3, 4]
            and state["drop"]["count"] >= 1 and bool(state["drop"]["dropped_at"]),
            f"phase={state['phase']} missing={state['high_availability']['window_missing']} drop={state['drop']}")
    fetch_at_drop = state["counters"]["high_fetch_count"]
    metrics["fetch_count_at_first_drop"] = fetch_at_drop
    metrics["dropped_at_1"] = state["drop"]["dropped_at"]

    status, master_dropped = c.text("/hls/master.m3u8")
    r.check("dropped master EXITS high variant (only low listed)",
            status == 200 and "low.m3u8" in master_dropped and "high.m3u8" not in master_dropped
            and "EXITED" in master_dropped, master_dropped)
    status, high_dropped = c.text("/hls/high.m3u8")
    try:
        high_err = json.loads(high_dropped)
    except json.JSONDecodeError:
        high_err = {}
    r.check("high.m3u8 returns 503 with missing detail while dropped",
            status == 503 and high_err.get("detail", {}).get("status") == "dropped"
            and 4 in high_err.get("detail", {}).get("missing", []),
            f"status={status} body={high_dropped[:200]}")
    status, low_now = c.text("/hls/low.m3u8")
    r.check("low playlist keeps advancing and stays available at edge=5",
            status == 200 and playlist_indexes(low_now) == [2, 3, 4],
            low_now.splitlines()[:8])
    st_code, low4 = c.bytes("/hls/segments/low/seg_004.ts")
    r.check("low seg_004 still downloadable during high drop",
            st_code == 200 and len(low4) > 188, f"status={st_code} len={len(low4)}")

    # ---- recovery path A: clear the specific fault -> gap filled
    status, _ = c.request(f"/api/faults/{fault_id}", method="DELETE")
    r.check("DELETE fault rule", status == 200, f"status={status}")
    state = wait_for(
        lambda: (lambda s: s if s["phase"] == "healthy" and s.get("recovery") else None)(
            c.json("/api/state")[1]),
        timeout=10, label="recovery after fault clear (gap_filled)")
    rec = state["recovery"]
    r.check("recovery via gap_filled at step 5 with timestamp",
            rec["reason"] == "gap_filled" and rec["recovery_step"] == 5
            and bool(rec["recovered_at"]) and rec["filled_index"] == 4,
            json.dumps(rec, ensure_ascii=False))
    metrics["recovered_at_fill"] = state["recovered_at"]
    metrics["recovery_fill_seconds"] = rec["drop_duration_s"]
    metrics["fetch_count_after_fill"] = state["counters"]["high_fetch_count"]
    r.check("recovery caused additional real high fetch attempts",
            state["counters"]["high_fetch_count"] > fetch_at_drop,
            f"at_drop={fetch_at_drop} after={state['counters']['high_fetch_count']}")

    status, master_rec = c.text("/hls/master.m3u8")
    status_l, low_rec = c.text("/hls/low.m3u8")
    status_h, high_rec = c.text("/hls/high.m3u8")
    r.check("recovered master lists both variants again",
            "high.m3u8" in master_rec and status_l == 200 and status_h == 200,
            f"master high line={'high.m3u8' in master_rec} pl status={status_l}/{status_h}")
    li = playlist_indexes(low_rec)
    hi = playlist_indexes(high_rec)
    r.check("post-recovery windows identical [2,3,4]", li == hi == [2, 3, 4], f"low={li} high={hi}")
    st_code, h4 = c.bytes("/hls/segments/high/seg_004.ts")
    ok4 = st_code == 200 and h4[0] == 0x47
    if media_dir is not None:
        ok4 &= h4 == (media_dir / "high" / "seg_004.ts").read_bytes()
    r.check("filled high seg_004 downloadable and byte-identical", ok4,
            f"status={st_code} len={len(h4)}")

    # ------------------------------------ 4 persistent error -> age-out recover
    status, res = c.json("/api/faults", method="POST", body={
        "rendition": "high", "segment": 7, "kind": "error",
        "note": "verify: persistent 500 on high seg 7"})
    r.check("arm persistent error fault on high seg 7", status == 201, f"status={status} {res}")

    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 6
    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 7
    wait_ready(c, [4, 5, 6])
    state = c.json("/api/state")[1]
    r.check("edge=7 window [4,7) excludes seg7 -> healthy while fault retries",
            state["phase"] == "healthy" and state["window"]["indices"] == [4, 5, 6],
            f"phase={state['phase']} window={state['window']['indices']} missing={state['high_availability']['window_missing']}")

    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 8
    state = wait_for(
        lambda: (lambda s: s if s["phase"] == "dropped" and 7 in s["high_availability"]["window_missing"] else None)(
            c.json("/api/state")[1]),
        timeout=5, label="drop at edge 8 (window [5,8) contains 7)")
    r.check("edge=8 -> DROPPED with missing seg7",
            state["edge"] == 8 and state["window"]["indices"] == [5, 6, 7],
            f"edge={state['edge']} phase={state['phase']} missing={state['high_availability']['window_missing']}")
    metrics["dropped_at_2"] = state["drop"]["dropped_at"]
    # At edge=8 the prefetch horizon is edge+2=10, so the anchor segments for
    # the upcoming windows are fetched now.
    wait_ready(c, [8, 9, 10])

    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 9
    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 10
    state = c.json("/api/state")[1]
    r.check("still dropped at edge=10 window [7,10) contains never-fetched seg7",
            state["phase"] == "dropped" and state["window"]["indices"] == [7, 8, 9]
            and 7 in state["high_availability"]["window_missing"],
            f"phase={state['phase']} window={state['window']['indices']}")
    wait_ready(c, [10, 11])

    c.json("/api/low/advance", method="POST", body={"count": 1})  # edge 11
    state = wait_for(
        lambda: (lambda s: s if s["phase"] == "healthy" and s.get("recovery")
                  and s["recovery"]["reason"] == "gap_aged_out" else None)(c.json("/api/state")[1]),
        timeout=5, label="age-out recovery at edge 11")
    rec2 = state["recovery"]
    r.check("seg7 gap aged out at edge=11 -> recovery gap_aged_out",
            rec2["recovery_step"] == 11 and rec2["window"] == [8, 11]
            and bool(rec2["recovered_at"]), json.dumps(rec2, ensure_ascii=False))
    metrics["recovered_at_ageout"] = state["recovered_at"]
    seg7 = next(x for x in state["high_segments"] if x["index"] == 7)
    r.check("seg7 was never successfully read (fault persisted)",
            seg7["status"] in ("failed", "pending") and seg7["attempts"] >= 1,
            f"seg7={seg7}")
    status, master_age = c.text("/hls/master.m3u8")
    status_l, low_age = c.text("/hls/low.m3u8")
    status_h, high_age = c.text("/hls/high.m3u8")
    r.check("after age-out recovery windows are [8,11) and both playlists serve",
            "high.m3u8" in master_age and playlist_indexes(low_age) == playlist_indexes(high_age) == [8, 9, 10]
            and status_l == 200 and status_h == 200,
            f"low={playlist_indexes(low_age)} high={playlist_indexes(high_age)}")
    for i in (8, 9, 10):
        sc, dlo = c.bytes(f"/hls/segments/low/seg_{i:03d}.ts")
        sh, dhi = c.bytes(f"/hls/segments/high/seg_{i:03d}.ts")
        ok = sc == 200 and sh == 200 and dlo[0] == 0x47 and dhi[0] == 0x47
        if media_dir is not None:
            ok &= dlo == (media_dir / "low" / f"seg_{i:03d}.ts").read_bytes()
            ok &= dhi == (media_dir / "high" / f"seg_{i:03d}.ts").read_bytes()
        r.check(f"aged window segments {i} both tiers downloadable", ok,
                f"low={sc}/{len(dlo)} high={sh}/{len(dhi)}")

    # --------------------------------------------- 5 delay fault -> late arrival
    c.json("/api/reset", method="POST", body={})
    wait_for(lambda: c.json("/api/state")[1]["edge"] == 0, label="reset settle")
    DELAY_S = 3.0
    status, res = c.json("/api/faults", method="POST", body={
        "rendition": "high", "segment": 4, "kind": "delay",
        "delay_seconds": DELAY_S, "once": True,
        "note": "verify: delayed high seg 4"})
    r.check("arm one-shot delay 3s on high seg 4", status == 201, f"status={status} {res}")
    # Race the delayed fetch: advance five steps immediately so edge=5 while the
    # segment is still in flight.
    for _ in range(5):
        c.json("/api/low/advance", method="POST", body={"count": 1})
    state = c.json("/api/state")[1]
    r.check("rapid advances reach edge=5 with seg4 still missing -> dropped",
            state["edge"] == 5 and state["phase"] == "dropped"
            and 4 in state["high_availability"]["window_missing"],
            f"edge={state['edge']} phase={state['phase']} avail={state['high_availability']}")
    state = wait_for(
        lambda: (lambda s: s if s["phase"] == "healthy" and s.get("recovery")
                  and s["recovery"]["reason"] == "gap_filled" else None)(c.json("/api/state")[1]),
        timeout=10, label="delayed seg4 arrives and recovers")
    r.check("late delayed segment arrives -> gap_filled recovery",
            state["recovery"]["filled_index"] == 4 and state["recovery"]["recovery_step"] == 5,
            json.dumps(state["recovery"], ensure_ascii=False))
    seg4 = next(x for x in state["high_segments"] if x["index"] == 4)
    r.check("delayed seg4 needed exactly one fetch attempt (one-shot)",
            seg4["attempts"] == 1 and seg4["status"] == "ready", f"seg4={seg4}")
    events = c.json("/api/events?limit=200")[1].get("events", [])
    ok_ev = next((e for e in events if e.get("type") == "high_fetch_ok" and e.get("segment") == 4), None)
    r.check("event timing proves real origin delay (>=2.5s measured)",
            ok_ev is not None and ok_ev.get("elapsed_ms", 0) >= 2500,
            f"event={ok_ev}")
    if o is not None:
        stats = o.json("/admin/stats")[1]
        bucket = stats.get("per_segment", {}).get("high/004", {})
        r.check("origin stats record the delayed hit exactly once",
                bucket.get("delayed") == 1 and bucket.get("requests") == 1,
                f"bucket={bucket}")
    metrics["delay_recovery_at"] = state["recovered_at"]
    metrics["final_high_fetch_count"] = state["counters"]["high_fetch_count"]
    metrics["final_recovered_at"] = state["recovered_at"]

    # ------------------------------------------------------- 6 final sweep
    status, master_final = c.text("/hls/master.m3u8")
    status, lf = c.text("/hls/low.m3u8")
    status, hf = c.text("/hls/high.m3u8")
    final_idx = playlist_indexes(hf)
    sweep_ok = True
    sweep_detail = []
    for rend, pl in (("low", lf), ("high", hf)):
        for i in playlist_indexes(pl):
            sc, data = c.bytes(f"/hls/segments/{rend}/seg_{i:03d}.ts")
            good = sc == 200 and data and data[0] == 0x47
            if media_dir is not None and good:
                good = data == (media_dir / rend / f"seg_{i:03d}.ts").read_bytes()
            sweep_ok &= good
            sweep_detail.append(f"{rend}{i}:{sc}")
    r.check("final sweep: master has both and every listed segment downloads",
            "high.m3u8" in master_final and "low.m3u8" in master_final and sweep_ok,
            ",".join(sweep_detail))

    # --------------------------------------------- 7 auxiliary control routes
    status, ostats = c.json("/api/origin/stats")
    r.check("GET /api/origin/stats reports origin counters",
            status == 200 and isinstance(ostats, dict) and "total_requests" in ostats
            and ostats["total_requests"] > 0, f"status={status} keys={list(ostats)[:6]}")

    status, ev = c.json("/api/events?limit=10")
    r.check("GET /api/events returns the event trail",
            status == 200 and isinstance(ev.get("events"), list) and len(ev["events"]) > 0,
            f"status={status} n={len(ev.get('events', []))}")

    status, rep = c.json("/api/high/retry", method="POST", body={})
    r.check("POST /api/high/retry {} returns requeue list",
            status == 200 and rep.get("ok") is True and isinstance(rep.get("requeued"), list),
            f"status={status} body={str(rep)[:200]}")

    status_empty, _ = c.request("/api/high/retry", method="POST")
    r.check("POST /api/high/retry with empty body is accepted",
            status_empty == 200, f"status={status_empty}")

    status, clr = c.json("/api/faults/clear", method="POST", body={})
    r.check("POST /api/faults/clear clears origin rules and counters",
            status == 200 and clr.get("cleared") is True, f"status={status} body={clr}")

    report = {
        "base_url": base_url,
        "origin_url": origin_url,
        "ran_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "passed": r.failures == 0,
        "total_checks": len(r.checks),
        "failed_checks": r.failures,
        "metrics": metrics,
        "checks": r.checks,
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("\n" + "=" * 72)
    print(f"SCENARIO RESULT: {len(r.checks) - r.failures}/{len(r.checks)} checks passed")
    print(f"HEADLINE METRICS: high_fetch_count={metrics.get('final_high_fetch_count')} "
          f"recovered_at={metrics.get('final_recovered_at')}")
    print(f"REPORT: {report_path}")
    print("=" * 72)
    return 1 if r.failures else 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--base-url", default=__import__("os").environ.get("DRILL_BASE_URL", "http://127.0.0.1:8000"))
    ap.add_argument("--origin-url", default=__import__("os").environ.get("ORIGIN_BASE_URL", "http://127.0.0.1:8081"))
    ap.add_argument("--media-dir", default=str(REPO_ROOT / "media"))
    ap.add_argument("--report", default=str(REPO_ROOT / "verify_tmp" / "scenario_report.json"))
    args = ap.parse_args()
    media = Path(args.media_dir) if args.media_dir else None
    if media is not None and not (media / "manifest.json").is_file():
        print(f"media dir {media} has no manifest; byte comparison disabled", file=sys.stderr)
        media = None
    return run(args.base_url, args.origin_url, media, Path(args.report))


if __name__ == "__main__":
    raise SystemExit(main())
