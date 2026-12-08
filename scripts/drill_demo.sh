#!/usr/bin/env bash
# Guided curl walkthrough of the HLS high-bitrate late-arrival drill.
# Every call is exactly what the Swagger UI at /docs sends ("Try it out").
#
# Usage:
#   docker compose up -d --build      # or run origin + uvicorn locally
#   bash scripts/drill_demo.sh
#
# Override endpoints: DRILL_BASE_URL=http://localhost:8000 \
#                     ORIGIN_BASE_URL=http://localhost:8081 bash scripts/drill_demo.sh
set -euo pipefail

BASE="${DRILL_BASE_URL:-http://127.0.0.1:8000}"
CURL="curl -sS --max-time 30"

section() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
say() { printf '\n--- %s ---\n' "$*"; }

# wait_state <python-expression over state dict `s`> [timeout-seconds]
wait_state() {
  local expr="$1" timeout="${2:-15}"
  python3 - "$BASE" "$expr" "$timeout" <<'PY'
import json, sys, time, urllib.request
base, expr, timeout = sys.argv[1], sys.argv[2], float(sys.argv[3])
deadline = time.time() + timeout
last = None
while time.time() < deadline:
    try:
        with urllib.request.urlopen(base + "/api/state", timeout=3) as r:
            s = json.load(r)
        last = s
        if eval(expr, {"s": s}):  # noqa: S307 - operator-supplied local expression
            print(json.dumps({"edge": s["edge"], "phase": s["phase"],
                              "window": s["window"], "high_fetch_count": s["high_fetch_count"],
                              "recovery": s["recovery"]}, ensure_ascii=False, indent=2))
            sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        last = exc
    time.sleep(0.2)
print(f"timed out waiting for: {expr}; last={last!r}", file=sys.stderr)
sys.exit(1)
PY
}

section "0. health and docs"
$CURL "$BASE/healthz"; echo
echo "Open the interactive API: $BASE/docs   (control console: $BASE/console)"

section "1. reset and watch high tier prefetch ahead"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' | python3 -m json.tool
say "waiting until high segments 0-2 are fetched before the low edge moves..."
wait_state "s['counters']['high_distinct_segments_ready'] >= 3" 10

section "2. advance the LOW playlist one segment at a time (three clicks)"
for i in 1 2 3; do
  say "POST /api/low/advance {\"count\": 1}  (advance #$i)"
  $CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' \
    | python3 -c 'import json,sys; s=json.load(sys.stdin); print("edge=",s["edge"],"phase=",s["phase"],"window=",s["window"]["indices"])'
done

section "3. the same master lists both aligned variant playlists"
echo "---- master.m3u8"; $CURL "$BASE/hls/master.m3u8"
echo "---- low.m3u8";    $CURL "$BASE/hls/low.m3u8"
echo "---- high.m3u8";   $CURL "$BASE/hls/high.m3u8"
say "download one listed segment and check it is a TS packet stream:"
$CURL -o /tmp/drill_low_000.ts -w 'low seg_000: HTTP %{http_code}, %{size_download} bytes, content-type %{content_type}\n' \
  "$BASE/hls/segments/low/seg_000.ts"
$CURL -o /tmp/drill_high_000.ts -w 'high seg_000: HTTP %{http_code}, %{size_download} bytes, content-type %{content_type}\n' \
  "$BASE/hls/segments/high/seg_000.ts"

section "4. inject a READ FAILURE on high seg 4, then advance into its window"
$CURL -X POST "$BASE/api/faults" -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":4,"kind":"error","note":"walkthrough 500"}' | python3 -m json.tool
say "advance edge 3 -> 4 (window [1,4) still excludes seg4)"
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null
say "advance edge 4 -> 5 (window [2,5) now contains seg4 => high exits)"
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null
wait_state "s['phase']=='dropped' and 4 in s['high_availability']['window_missing']" 5
echo "---- master while dropped (high line gone):"; $CURL "$BASE/hls/master.m3u8"
echo "---- high.m3u8 status (expect 503):"; $CURL -sS -o /tmp/high503.json -w 'HTTP %{http_code}\n' "$BASE/hls/high.m3u8"
python3 -m json.tool /tmp/high503.json | head -30

section "5. clear the fault -> gap filled -> recovery"
FID=$($CURL "$BASE/api/faults" | python3 -c 'import json,sys; print(next((f["id"] for f in json.load(sys.stdin)["faults"] if f["segment"]==4), ""))')
echo "fault id for seg4: $FID"
if [ -n "$FID" ]; then $CURL -X DELETE "$BASE/api/faults/$FID"; echo; fi
wait_state "s['phase']=='healthy' and s.get('recovery') and s['recovery']['reason']=='gap_filled'" 10
say "master after recovery:"; $CURL "$BASE/hls/master.m3u8"

section "6. persistent failure + keep advancing -> miss the gap (age-out recovery)"
$CURL -X POST "$BASE/api/faults" -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":7,"kind":"error","note":"walkthrough persistent"}' >/dev/null
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null  # ->6
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null  # ->7
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null  # ->8 drop
wait_state "s['phase']=='dropped' and 7 in s['high_availability']['window_missing']" 5
wait_state "set([8,9,10]).issubset(set(s['high_availability']['ready']))" 8
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null  # ->9
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null  # ->10
wait_state "set([10,11]).issubset(set(s['high_availability']['ready']))" 8
$CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null  # ->11
wait_state "s['phase']=='healthy' and s['recovery']['reason']=='gap_aged_out'" 5

section "7. delay fault: the high segment arrives late but eventually restores"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
$CURL -X POST "$BASE/api/faults" -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":4,"kind":"delay","delay_seconds":3,"once":true}' >/dev/null
for _ in 1 2 3 4 5; do $CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
wait_state "s['phase']=='dropped'" 5
echo "seg4 is still in flight while the low window needs it..."
wait_state "s['phase']=='healthy' and s['recovery']['reason']=='gap_filled'" 12

section "8. headline result"
$CURL "$BASE/api/state" | python3 -c '
import json,sys
s=json.load(sys.stdin)
print("phase                 :", s["phase"])
print("edge / window         :", s["edge"], s["window"]["indices"])
print("high_fetch_count      :", s["high_fetch_count"], "(actual origin GET attempts)")
print("counters              :", json.dumps(s["counters"], ensure_ascii=False))
print("recovered_at (latest) :", s["recovered_at"])
print("recovery              :", json.dumps(s["recovery"], ensure_ascii=False))
'
echo
echo "Done. Browse $BASE/docs to drive the drill interactively."
