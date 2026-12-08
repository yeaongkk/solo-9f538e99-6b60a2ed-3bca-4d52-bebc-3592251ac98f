#!/usr/bin/env python3
"""Boot the REAL stack on localhost (origin + FastAPI/uvicorn) and run the
HTTP acceptance scenario. Used in environments without Docker; in the Docker
Compose delivery the equivalent is `scripts/verify_compose.sh`.

FastAPI/uvicorn are expected in --pylibs (default /tmp/pylibs) or the ambient
Python environment. The origin is stdlib-only.
"""
from __future__ import annotations

import argparse
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "tools"))

import http_scenario  # noqa: E402


def wait_health(url: str, timeout: float = 25.0) -> None:
    deadline = time.monotonic() + timeout
    last = "not started"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
            last = f"status {resp.status}"
        except Exception as exc:  # noqa: BLE001
            last = str(exc)
        time.sleep(0.3)
    raise RuntimeError(f"service at {url} never became healthy: {last}")


def spawn(cmd: list[str], env: dict, log_path: Path, cwd: Path | None = None) -> subprocess.Popen:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = log_path.open("wb")
    proc = subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, env=env,
                            stdout=log_fh, stderr=subprocess.STDOUT,
                            start_new_session=True)
    return proc


def stop(proc: subprocess.Popen) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
    except ProcessLookupError:
        return
    try:
        proc.wait(timeout=6)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--origin-port", type=int, default=18081)
    ap.add_argument("--drill-port", type=int, default=18000)
    ap.add_argument("--media-dir", default=str(REPO_ROOT / "media"))
    ap.add_argument("--pylibs", default=os.environ.get("VERIFY_PYLIBS", "/tmp/pylibs"))
    ap.add_argument("--report", default=str(REPO_ROOT / "verify_tmp" / "local_report.json"))
    args = ap.parse_args()

    log_dir = REPO_ROOT / "verify_tmp" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    py = sys.executable
    env = dict(os.environ)
    origin_proc: subprocess.Popen | None = None
    drill_proc: subprocess.Popen | None = None

    origin_env = dict(env)
    origin_env.update({
        "MEDIA_DIR": args.media_dir,
        "ORIGIN_PORT": str(args.origin_port),
        "SEGMENT_COUNT": "12",
        "PYTHONUNBUFFERED": "1",
    })
    origin_proc = spawn(
        [py, "-I", str(REPO_ROOT / "origin" / "origin_server.py")],
        origin_env, log_dir / "origin.log")

    drill_env = dict(env)
    pylibs = Path(args.pylibs)
    path_parts = []
    if pylibs.is_dir():
        path_parts.append(str(pylibs))
    path_parts.append(str(REPO_ROOT))
    drill_env["PYTHONPATH"] = os.pathsep.join(path_parts)
    drill_env.update({
        "ORIGIN_BASE_URL": f"http://127.0.0.1:{args.origin_port}",
        "DRILL_POLL_INTERVAL": "0.05",
        "DRILL_PREFETCH_AHEAD": "2",
        "DRILL_MAX_ATTEMPTS": "2",
        "DRILL_FETCH_TIMEOUT": "10",
        "PYTHONUNBUFFERED": "1",
    })
    drill_proc = spawn(
        [py, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(args.drill_port), "--log-level", "warning"],
        drill_env, log_dir / "drill.log", cwd=REPO_ROOT)

    rc = 2
    try:
        wait_health(f"http://127.0.0.1:{args.origin_port}/healthz")
        print(f"[verify-local] origin healthy on {args.origin_port}")
        wait_health(f"http://127.0.0.1:{args.drill_port}/healthz", timeout=30)
        print(f"[verify-local] drill healthy on {args.drill_port}")
        rc = http_scenario.run(
            f"http://127.0.0.1:{args.drill_port}",
            f"http://127.0.0.1:{args.origin_port}",
            Path(args.media_dir),
            Path(args.report),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"[verify-local] harness error: {exc}", file=sys.stderr)
        print("---- drill log tail ----")
        try:
            print((log_dir / "drill.log").read_text()[-4000:])
        except OSError:
            pass
        print("---- origin log tail ----")
        try:
            print((log_dir / "origin.log").read_text()[-2000:])
        except OSError:
            pass
        rc = 3
    finally:
        if drill_proc is not None:
            stop(drill_proc)
        if origin_proc is not None:
            stop(origin_proc)
        print(f"[verify-local] servers stopped; logs in {log_dir}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
