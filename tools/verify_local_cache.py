#!/usr/bin/env python3
"""Boot the real stack with a TINY high-cache memory budget and run the
two-tier cache acceptance scenario (tools/cache_scenario.py).

Used in environments without Docker; the Docker Compose delivery sets the
same small DRILL_HIGH_CACHE_MEMORY_BYTES via docker-compose.yml.
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import cache_scenario  # noqa: E402
from verify_local import spawn, stop, wait_health  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--origin-port", type=int, default=18081)
    ap.add_argument("--drill-port", type=int, default=18000)
    ap.add_argument("--media-dir", default=str(REPO_ROOT / "media"))
    ap.add_argument("--pylibs", default=os.environ.get("VERIFY_PYLIBS", "/tmp/pylibs"))
    ap.add_argument("--memory-limit", type=int, default=100)
    ap.add_argument("--report", default=str(REPO_ROOT / "verify_tmp" / "cache_report.json"))
    args = ap.parse_args()

    log_dir = REPO_ROOT / "verify_tmp" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    env = dict(os.environ)
    spool = f"/tmp/hls-drill-cache-verify-{args.drill_port}"

    origin_env = dict(env)
    origin_env.update({
        "MEDIA_DIR": args.media_dir,
        "ORIGIN_PORT": str(args.origin_port),
        "SEGMENT_COUNT": "12",
        "PYTHONUNBUFFERED": "1",
    })
    origin_proc = spawn(
        [py, "-I", str(REPO_ROOT / "origin" / "origin_server.py")],
        origin_env, log_dir / "cache_origin.log")

    pylibs = Path(args.pylibs)
    path_parts = []
    if pylibs.is_dir():
        path_parts.append(str(pylibs))
    path_parts.append(str(REPO_ROOT))
    drill_env = dict(env)
    drill_env["PYTHONPATH"] = os.pathsep.join(path_parts)
    drill_env.update({
        "ORIGIN_BASE_URL": f"http://127.0.0.1:{args.origin_port}",
        "DRILL_POLL_INTERVAL": "0.05",
        "DRILL_PREFETCH_AHEAD": "2",
        "DRILL_MAX_ATTEMPTS": "3",
        "DRILL_FETCH_TIMEOUT": "10",
        "DRILL_HIGH_CACHE_MEMORY_BYTES": str(args.memory_limit),
        "DRILL_SPOOL_DIR": spool,
        "PYTHONUNBUFFERED": "1",
    })
    drill_proc = spawn(
        [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(args.drill_port), "--log-level", "warning"],
        drill_env, log_dir / "cache_drill.log", cwd=REPO_ROOT)

    rc = 2
    try:
        wait_health(f"http://127.0.0.1:{args.origin_port}/healthz")
        print(f"[verify-cache] origin healthy on {args.origin_port}")
        wait_health(f"http://127.0.0.1:{args.drill_port}/healthz", timeout=30)
        print(f"[verify-cache] drill healthy on {args.drill_port} "
              f"(memory_limit={args.memory_limit} spool={spool})")
        rc = cache_scenario.run(
            f"http://127.0.0.1:{args.drill_port}",
            f"http://127.0.0.1:{args.origin_port}",
            Path(args.media_dir), Path(args.report), args.memory_limit)
    except Exception as exc:  # noqa: BLE001
        print(f"[verify-cache] harness error: {exc}", file=sys.stderr)
        rc = 3
    finally:
        stop(drill_proc)
        stop(origin_proc)
        print(f"[verify-cache] servers stopped; spool={spool}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
