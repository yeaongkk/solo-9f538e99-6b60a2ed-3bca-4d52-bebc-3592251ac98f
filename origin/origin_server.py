#!/usr/bin/env python3
"""Local HTTP origin for the HLS drill.

Serves the committed TS sample tree over plain HTTP and exposes a tiny admin
API used by the drill control plane to inject origin-side faults:

    POST /admin/faults          {"rendition":"high","segment":4,
                                 "kind":"delay"|"error",
                                 "delay_seconds":2.0,"once":true}
    GET  /admin/faults          list active rules + hit counters
    DELETE /admin/faults/<id>   remove one rule
    POST /admin/faults/clear    remove all rules (and reset counters)
    GET  /admin/stats           request counters per rendition/segment
    GET  /healthz

Fault behaviour is exercised on REAL segment GETs, so the drill's high-tier
fetcher genuinely observes delayed responses and HTTP 500 read failures and
its fetch counter counts real origin requests.

Stdlib only; designed to run as its own Docker Compose service.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

# In the image the script lives at /srv/origin_server.py and media at /media;
# in a checkout it lives at <repo>/origin/origin_server.py with media at
# <repo>/media. The relative default therefore works in both layouts; compose
# and the Dockerfile set MEDIA_DIR explicitly as well.
_DEFAULT_MEDIA_DIR = Path(__file__).resolve().parent.parent / "media"
MEDIA_DIR = Path(os.environ.get("MEDIA_DIR", str(_DEFAULT_MEDIA_DIR))).resolve()
HOST = os.environ.get("ORIGIN_HOST", "0.0.0.0")
PORT = int(os.environ.get("ORIGIN_PORT", os.environ.get("PORT", "8081")))

VALID_RENDITIONS = ("low", "high")
SEGMENT_COUNT = int(os.environ.get("SEGMENT_COUNT", "12"))


class FaultStore:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.rules: dict[str, dict] = {}
        # counters: (rendition, segment_index) -> {"requests": n, "delayed": n, "errored": n}
        self.stats: dict[tuple[str, int], dict[str, int]] = {}
        self.total_requests = 0

    def _bucket(self, rendition: str, segment: int) -> dict[str, int]:
        key = (rendition, segment)
        if key not in self.stats:
            self.stats[key] = {"requests": 0, "delayed": 0, "errored": 0}
        return self.stats[key]

    def add(self, payload: dict) -> dict:
        kind = payload.get("kind")
        if kind not in ("delay", "error"):
            raise ValueError("kind must be 'delay' or 'error'")
        rendition = payload.get("rendition", "high")
        if rendition not in VALID_RENDITIONS:
            raise ValueError(f"rendition must be one of {VALID_RENDITIONS}")
        segment = payload.get("segment")
        if not isinstance(segment, int) or not (0 <= segment < SEGMENT_COUNT):
            raise ValueError(f"segment must be an int in [0, {SEGMENT_COUNT - 1}]")
        delay = float(payload.get("delay_seconds", 1.0))
        if not (0.0 <= delay <= 60.0):
            raise ValueError("delay_seconds must be in [0, 60]")
        # Delay rules default to one-shot (the late segment eventually arrives);
        # error rules default to persistent until explicitly cleared.
        once = payload.get("once")
        if once is None:
            once = kind == "delay"
        rule = {
            "id": "f-" + uuid.uuid4().hex[:8],
            "rendition": rendition,
            "segment": segment,
            "kind": kind,
            "delay_seconds": delay,
            "once": bool(once),
            "note": str(payload.get("note", ""))[:200],
            "created_at": time.time(),
            "hits": 0,
            "active": True,
        }
        with self.lock:
            self.rules[rule["id"]] = rule
        return dict(rule)

    def remove(self, fid: str) -> bool:
        with self.lock:
            return self.rules.pop(fid, None) is not None

    def clear(self) -> None:
        with self.lock:
            self.rules.clear()
            self.stats.clear()
            self.total_requests = 0

    def list_rules(self) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.rules.values()]

    def stats_snapshot(self) -> dict:
        with self.lock:
            return {
                "total_requests": self.total_requests,
                "per_segment": {
                    f"{r}/{i:03d}": dict(v) for (r, i), v in sorted(self.stats.items())
                },
                "rules": [dict(r) for r in self.rules.values()],
            }

    def inspect(self, rendition: str, segment: int) -> dict | None:
        """Return a matching active rule and account for the request."""
        with self.lock:
            self.total_requests += 1
            bucket = self._bucket(rendition, segment)
            bucket["requests"] += 1
            for rule in self.rules.values():
                if (
                    rule["active"]
                    and rule["rendition"] == rendition
                    and rule["segment"] == segment
                ):
                    rule["hits"] += 1
                    if rule["kind"] == "delay":
                        bucket["delayed"] += 1
                    else:
                        bucket["errored"] += 1
                    if rule["once"]:
                        rule["active"] = False
                        self.rules.pop(rule["id"], None)
                    return dict(rule)
        return None


STORE = FaultStore()


class OriginHandler(BaseHTTPRequestHandler):
    server_version = "HlsDrillOrigin/1.0"

    # -- helpers -------------------------------------------------------------
    def _send_json(self, status: int, obj: dict | list) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _read_json_body(self) -> dict:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 65536))
        try:
            data = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid JSON body: {exc}") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib signature
        stamp = time.strftime("%H:%M:%S")
        print(f"[origin {stamp}] {self.address_string()} {fmt % args}", flush=True)

    # -- routing -------------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(200, {"ok": True, "service": "hls-drill-origin",
                                  "media_dir": str(MEDIA_DIR)})
            return
        if path == "/admin/faults":
            self._send_json(200, {"rules": STORE.list_rules()})
            return
        if path == "/admin/stats":
            self._send_json(200, STORE.stats_snapshot())
            return
        if path == "/manifest.json":
            self._serve_file(MEDIA_DIR / "manifest.json", "application/json")
            return
        self._serve_segment(path)

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/admin/faults":
            try:
                rule = STORE.add(self._read_json_body())
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            print(f"[origin] fault armed: {rule['id']} {rule['rendition']} "
                  f"seg={rule['segment']} {rule['kind']} "
                  f"delay={rule['delay_seconds']}s once={rule['once']}", flush=True)
            self._send_json(201, {"rule": rule})
            return
        if path == "/admin/faults/clear":
            STORE.clear()
            print("[origin] all faults and counters cleared", flush=True)
            self._send_json(200, {"cleared": True})
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        prefix = "/admin/faults/"
        if path.startswith(prefix):
            fid = path[len(prefix):].strip("/")
            ok = STORE.remove(fid)
            self._send_json(200 if ok else 404, {"removed": ok, "id": fid})
            return
        self._send_json(404, {"error": "not found", "path": path})

    # -- media ---------------------------------------------------------------
    def _serve_segment(self, path: str) -> None:
        # Expected: /<rendition>/seg_<nnn>.ts
        parts = [p for p in path.split("/") if p]
        if len(parts) != 2 or parts[0] not in VALID_RENDITIONS:
            self._send_json(404, {"error": "unknown media path", "path": path})
            return
        rendition, filename = parts
        if not (filename.startswith("seg_") and filename.endswith(".ts")):
            self._send_json(404, {"error": "bad segment name", "path": path})
            return
        try:
            segment = int(filename[4:7])
        except ValueError:
            self._send_json(404, {"error": "bad segment index", "filename": filename})
            return
        if not (0 <= segment < SEGMENT_COUNT) or filename != f"seg_{segment:03d}.ts":
            self._send_json(404, {"error": "segment out of range", "segment": segment})
            return

        rule = STORE.inspect(rendition, segment)
        if rule is not None and rule["kind"] == "error":
            self.log_message("INJECTED ERROR %s seg=%s -> 500 (rule %s)",
                             rendition, segment, rule["id"])
            self._send_json(500, {
                "error": "injected read failure",
                "rendition": rendition,
                "segment": segment,
                "rule_id": rule["id"],
            })
            return

        target = (MEDIA_DIR / rendition / filename).resolve()
        try:
            target.relative_to(MEDIA_DIR.resolve())
        except ValueError:
            self._send_json(403, {"error": "path escape"})
            return
        if not target.is_file():
            self._send_json(404, {"error": "segment file missing", "path": path})
            return

        if rule is not None and rule["kind"] == "delay":
            delay = float(rule["delay_seconds"])
            self.log_message("INJECTED DELAY %s seg=%s for %.2fs (rule %s, once=%s)",
                              rendition, segment, delay, rule["id"], rule["once"])
            time.sleep(delay)

        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "video/mp2t")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Drill-Segment", f"{rendition}/{segment:03d}")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)
        self.log_message("GET %s -> 200 %d bytes%s", path, len(data),
                         " (delayed)" if rule and rule["kind"] == "delay" else "")

    def _serve_file(self, target: Path, ctype: str) -> None:
        if not target.is_file():
            self._send_json(404, {"error": "missing", "path": str(target)})
            return
        data = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)


def main() -> int:
    if not MEDIA_DIR.is_dir():
        print(f"origin: media dir not found: {MEDIA_DIR}", flush=True)
        return 2
    server = ThreadingHTTPServer((HOST, PORT), OriginHandler)
    print(f"[origin] HLS drill origin listening on http://{HOST}:{PORT} "
          f"media={MEDIA_DIR} segments={SEGMENT_COUNT}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
