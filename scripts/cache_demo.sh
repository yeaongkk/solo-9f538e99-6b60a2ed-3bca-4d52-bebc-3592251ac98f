#!/usr/bin/env bash
# Guided curl walkthrough of the BOUNDED TWO-TIER HIGH CACHE.
# Mirrors what the Swagger UI at /docs sends; works against the Docker
# Compose stack (DRILL_HIGH_CACHE_MEMORY_BYTES=700000) or a local uvicorn.
#
# It demonstrates:
#   1. small memory budget -> bodies spill to local temp files but the high
#      playlist is still published;
#   2. /api/state shows RAM/disk body occupancy and actual temp-file bytes;
#   3. downloading a disk-spilled segment reads straight from the cache
#      (byte-identical), with read bytes accounted;
#   4. an injected temp-file write failure retries under the normal fetch
#      rules while other ready segments keep downloading;
#   5. reset clears the round cache and a late in-flight body is discarded.
#
# Usage:
#   docker compose up -d --build
#   bash scripts/cache_demo.sh
set -euo pipefail

BASE="${DRILL_BASE_URL:-http://127.0.0.1:8000}"
CURL="curl -sS --max-time 30"
section() { printf '\n\033[1;36m=== %s ===\033[0m\n' "$*"; }
say() { printf '\n--- %s ---\n' "$*"; }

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
        if eval(expr, {"s": s}):  # noqa: S307 - local operator expression
            sys.exit(0)
    except Exception as exc:  # noqa: BLE001
        last = exc
    time.sleep(0.2)
print(f"timed out: {expr}; last={last!r}", file=sys.stderr)
sys.exit(1)
PY
}

section "0. reset and prefetch under the small memory budget"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
wait_state "s['counters']['high_distinct_segments_ready'] >= 3" 10
$CURL "$BASE/api/state" | python3 -c '
import json,sys
c=json.load(sys.stdin)["cache"]
print("memory_limit_bytes      :", c["memory_limit_bytes"])
print("memory_body_bytes       :", c["memory_body_bytes"], "(RAM bodies)")
print("memory_reserved_inflight:", c["memory_reserved_inflight_bytes"])
print("disk_body_bytes         :", c["disk_body_bytes"], "(temp-file bodies)")
print("memory/disk entries     :", c["memory_entry_count"], "/", c["disk_entry_count"])
print("temp_file_write_bytes   :", c["temp_file_write_bytes"])
print("temp_file_read_bytes    :", c["temp_file_read_bytes"])
print("tiers                   :", [(x["index"], x["tier"]) for x in c["segments"]])
'

section "1. advance to edge=3 and confirm the high playlist is still published"
for _ in 1 2 3; do
  $CURL -X POST "$BASE/api/low/advance" -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null
done
wait_state "s['phase']=='healthy'" 8
echo "---- master.m3u8"; $CURL "$BASE/hls/master.m3u8"
echo "---- high.m3u8";   $CURL "$BASE/hls/high.m3u8"

section "2. download a disk-spilled high segment straight from the cache"
DISK_SEG=$($CURL "$BASE/api/state" | python3 -c '
import json,sys
segs=json.load(sys.stdin)["cache"]["segments"]
print(next((x["index"] for x in segs if x["tier"]=="disk"), segs[0]["index"]))')
say "downloading disk-tier seg $DISK_SEG"
$CURL -o "/tmp/cache_demo_seg_${DISK_SEG}.ts" -w 'HTTP %{http_code}, %{size_download} bytes\n' \
  "$BASE/hls/segments/high/seg_$(printf '%03d' "$DISK_SEG").ts"
$CURL "$BASE/api/state" | python3 -c '
import json,sys
c=json.load(sys.stdin)["cache"]
print("temp_file_read_bytes now:", c["temp_file_read_bytes"],
      "(disk reads are counted; RAM reads are not)")
'

section "3. inject a temp-file write failure and watch the retry"
# Pick a currently disk-tier ready segment so its re-fetch must spill again.
TARGET=$($CURL "$BASE/api/state" | python3 -c '
import json,sys
segs=json.load(sys.stdin)["cache"]["segments"]
print(next((x["index"] for x in segs if x["tier"]=="disk"), segs[0]["index"]))')
$CURL -X POST "$BASE/api/cache/write-fault" -H 'Content-Type: application/json' -d '{"count":1}'
echo
$CURL -X POST "$BASE/api/high/retry" -H 'Content-Type: application/json' \
  -d "{\"segment\":$TARGET}" >/dev/null
wait_state "next(x for x in s['high_segments'] if x['index']==$TARGET)['status']=='ready' and next(x for x in s['high_segments'] if x['index']==$TARGET)['attempts']>=2" 12
$CURL "$BASE/api/state" | python3 -c '
import json,sys
s=json.load(sys.stdin)
seg=next(x for x in s["high_segments"] if x["index"]=='"$TARGET"')
print("seg", seg["index"], "status=", seg["status"], "attempts=", seg["attempts"],
      "tier=", seg["storage_tier"])
print("cache_write_failures:", s["counters"]["cache_write_failures"])
print("other ready segments :", [i for i in s["high_availability"]["ready"] if i!='"$TARGET"'])
'
say "other ready segments still download:"
$CURL -o /dev/null -w 'another high seg HTTP %{http_code}\n' \
  "$BASE/hls/segments/high/seg_$(printf '%03d' "$(( (TARGET+1) % 3 ))").ts"

section "4. reset clears this round (RAM bodies + temp files + counters)"
$CURL -X POST "$BASE/api/reset" -H 'Content-Type: application/json' -d '{}' >/dev/null
wait_state "s['counters']['high_distinct_segments_ready'] >= 3" 10
$CURL "$BASE/api/state" | python3 -c '
import json,sys
c=json.load(sys.stdin)["cache"]
print("entry_count            :", c["entry_count"])
print("temp_files_created     :", c["temp_files_created"], "(restarted at 0 for the round)")
print("temp_file_write_bytes  :", c["temp_file_write_bytes"])
print("write_failures         :", c["write_failures"], "(injection disarmed by reset)")
'

echo
echo "Done. Browse $BASE/docs or $BASE/console."
