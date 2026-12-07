#!/usr/bin/env bash
# Runnable curl walkthrough for the Cold-to-Hot Retrieval API.
#
# Prerequisites: the stack is up (docker compose up --build) and curl/python3
# are available.  Override the target with BASE_URL=http://host:port.
#
# Scenarios:
#   A. issue a short-TTL link for the 8 MiB sample, start a rate-limited slow
#      download, let the TTL expire while the download is still running,
#      observe 410 for new downloads and successful completion of the old one,
#      then watch the hot copy be deleted and quota returned.
#   B. fill the 12 MiB shared hot quota (8 + 4 MiB) and observe HTTP 507 for
#      the third retrieval while existing downloads keep working; release and
#      confirm the space comes back.
#   C. shared copy: request the SAME recording twice -> two independent links
#      but only one hot copy and one copy's reserved bytes; release one link
#      (410 for it, the other keeps working), release the last -> reclaimed.
set -euo pipefail

BASE="${BASE_URL:-http://127.0.0.1:8000}"
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$HERE/.."
MANIFEST="$REPO/cold/manifest.json"
WORK_FILE="$(mktemp -t cold-retrieval-demo-XXXXXX.bin)"
EXPIRED_BODY="$(mktemp -t cold-retrieval-expired-XXXXXX.json)"
CAP_BODY="$(mktemp -t cold-retrieval-cap-XXXXXX.json)"
OTHER_FILE="$(mktemp -t cold-retrieval-other-XXXXXX.mp4)"
trap 'rm -f "$WORK_FILE" "$EXPIRED_BODY" "$CAP_BODY" "$OTHER_FILE"' EXIT

for bin in curl python3 sha256sum stat; do
  command -v "$bin" >/dev/null 2>&1 || { echo "required command not found: $bin" >&2; exit 1; }
done

jget() { python3 -c 'import json,sys; d=json.load(sys.stdin); print(d.get(sys.argv[1], ""))' "$1"; }
manifest_digest() { # video_id -> sha256 from the bundled manifest
  python3 -c 'import json,sys; m=json.load(open(sys.argv[1])); vid=sys.argv[2]; print(next(v["sha256"] for v in m["videos"] if v["video_id"]==vid))' "$MANIFEST" "$1"
}
wait_health() {
  for _ in $(seq 1 60); do
    if curl -fsS "$BASE/healthz" >/dev/null 2>&1; then return 0; fi
    sleep 0.5
  done
  echo "service not healthy at $BASE" >&2; exit 1
}
poll_status() { # rid expected_status [timeout_seconds]
  local rid="$1" expected="$2" timeout="${3:-15}" i st=""
  for ((i=0; i<timeout*10; i++)); do
    st="$(curl -fsS "$BASE/api/retrievals/$rid" | jget status)"
    if [[ "$st" == "$expected" ]]; then return 0; fi
    sleep 0.1
  done
  echo "retrieval $rid did not reach $expected (last=$st)" >&2; return 1
}
print_session_line() {
  python3 -c 'import json,sys; d=json.load(sys.stdin); print("    status=%s expired=%s active=%s downloads=%s expires=%s" % (d["status"], d["expired"], d["active_downloads"], d["download_count"], d.get("expires_at")))'
}
print_capacity() {
  python3 -c 'import json,sys; c=json.load(sys.stdin)["capacity"]; print("    capacity reserved=%s / limit=%s (available=%s)" % (c["reserved_bytes"], c["limit_bytes"], c["available_bytes"]))'
}

echo "=============================================================="
echo " Cold-to-Hot Retrieval demo  ->  $BASE"
echo "=============================================================="
wait_health
echo "[1] health:"
curl -fsS "$BASE/healthz" | python3 -m json.tool

echo; echo "[2] cold manifest (size + sha256):"
curl -fsS "$BASE/api/videos" | python3 -c '
import json, sys
d = json.load(sys.stdin)
for v in d["videos"]:
    print("  %-32s %9d B  %s..." % (v["video_id"], v["size_bytes"], v["sha256"][:24]))'

# ------------------------------------------------------- Scenario A: expiry
VIDEO_A="cam-gate-03-20261206-1000"   # 8 MiB
TTL_A="3"
echo; echo "[3] Scenario A: retrieve $VIDEO_A with ttl_seconds=$TTL_A"
RESP_A="$(curl -fsS -X POST "$BASE/api/retrievals" -H 'Content-Type: application/json' \
  -d "{\"video_id\":\"$VIDEO_A\",\"ttl_seconds\":$TTL_A}")"
echo "$RESP_A" | python3 -m json.tool
RID_A="$(printf '%s' "$RESP_A" | jget retrieval_id)"
DL_A="$(printf '%s' "$RESP_A" | jget download_url)"
EXPECTED_SHA="$(manifest_digest "$VIDEO_A")"

echo; echo "[4] start a SLOW download (500 KB/s) in the background ..."
curl -sS --limit-rate 500k -o "$WORK_FILE" "$BASE$DL_A" &
CURL_PID=$!
echo "    curl pid=$CURL_PID writing $WORK_FILE"

echo "    sleeping 4s so the ${TTL_A}s link expires while download runs ..."
sleep 4

echo "[5] session state at/after expiry (active_downloads should be 1):"
curl -fsS "$BASE/api/retrievals/$RID_A" | python3 -m json.tool

echo "[6] explicit reaping must keep the copy while the download is active:"
curl -fsS -X POST "$BASE/api/admin/reap" | python3 -m json.tool

echo "[7] a NEW download on the expired link must be rejected with 410:"
CODE_NEW="$(curl -sS -o "$EXPIRED_BODY" -w '%{http_code}' "$BASE$DL_A")"
echo "    HTTP $CODE_NEW"
python3 -m json.tool "$EXPIRED_BODY" || cat "$EXPIRED_BODY"
[[ "$CODE_NEW" == "410" ]] || { echo "expected 410, got $CODE_NEW" >&2; exit 1; }

echo "[8] waiting for the in-flight download to finish ..."
wait "$CURL_PID"
ACTUAL_SHA="$(sha256sum "$WORK_FILE" | awk '{print $1}')"
ACTUAL_SIZE="$(stat -c%s "$WORK_FILE")"
echo "    downloaded $ACTUAL_SIZE bytes"
echo "    sha256 actual   = $ACTUAL_SHA"
echo "    sha256 manifest = $EXPECTED_SHA"
[[ "$ACTUAL_SHA" == "$EXPECTED_SHA" ]] || { echo "checksum mismatch" >&2; exit 1; }
echo "    byte-accurate download verified OK"

echo "[9] waiting for post-download deletion + quota return ..."
poll_status "$RID_A" deleted 15
curl -fsS "$BASE/api/retrievals/$RID_A" | print_session_line
curl -fsS "$BASE/healthz" | print_capacity

# ------------------------------------------------- Scenario B: capacity cap
echo; echo "[10] Scenario B: shared 12 MiB cap (samples 8 + 4 + 1 MiB)"
RESP_8="$(curl -fsS -X POST "$BASE/api/retrievals" -H 'Content-Type: application/json' \
  -d '{"video_id":"cam-gate-03-20261206-1000","ttl_seconds":60}')"
RID_8="$(printf '%s' "$RESP_8" | jget retrieval_id)"
RESP_4="$(curl -fsS -X POST "$BASE/api/retrievals" -H 'Content-Type: application/json' \
  -d '{"video_id":"cam-west-02-20261206-0900","ttl_seconds":60}')"
RID_4="$(printf '%s' "$RESP_4" | jget retrieval_id)"
echo "     8 MiB retrieval: $RID_8"
echo "     4 MiB retrieval: $RID_4  (sum=12 MiB = cap)"

echo "[11] third retrieval (1 MiB) must be rejected with 507:"
CODE_CAP="$(curl -sS -o "$CAP_BODY" -w '%{http_code}' \
  -X POST "$BASE/api/retrievals" -H 'Content-Type: application/json' \
  -d '{"video_id":"cam-east-01-20261206-0800","ttl_seconds":60}')"
echo "     HTTP $CODE_CAP"
python3 -m json.tool "$CAP_BODY" || cat "$CAP_BODY"
[[ "$CODE_CAP" == "507" ]] || { echo "expected 507, got $CODE_CAP" >&2; exit 1; }

echo "[12] existing retrieval (4 MiB) still downloads fine:"
curl -fsS -o "$OTHER_FILE" "$BASE/api/retrievals/$RID_4/download"
SHA_4="$(sha256sum "$OTHER_FILE" | awk '{print $1}')"
EXP_4="$(manifest_digest cam-west-02-20261206-0900)"
[[ "$SHA_4" == "$EXP_4" ]] && echo "     4 MiB download checksum OK" || { echo "other download mismatch" >&2; exit 1; }

echo "[13] cleanup releases both copies:"
curl -fsS -X DELETE "$BASE/api/retrievals/$RID_8" >/dev/null
curl -fsS -X DELETE "$BASE/api/retrievals/$RID_4" >/dev/null
curl -fsS -X POST "$BASE/api/admin/reap" >/dev/null
sleep 1
curl -fsS "$BASE/healthz" | print_capacity

# --------------------------------------- Scenario C: shared copy, many links
echo; echo "[14] Scenario C: two requests for the SAME 8 MiB recording"
RESP_C1="$(curl -fsS -X POST "$BASE/api/retrievals" -H 'Content-Type: application/json' \
  -d '{"video_id":"cam-gate-03-20261206-1000","ttl_seconds":60}')"
RESP_C2="$(curl -fsS -X POST "$BASE/api/retrievals" -H 'Content-Type: application/json' \
  -d '{"video_id":"cam-gate-03-20261206-1000","ttl_seconds":30}')"
RID_C1="$(printf '%s' "$RESP_C1" | jget retrieval_id)"
RID_C2="$(printf '%s' "$RESP_C2" | jget retrieval_id)"
COPY_C1="$(printf '%s' "$RESP_C1" | jget copy_id)"
COPY_C2="$(printf '%s' "$RESP_C2" | jget copy_id)"
echo "     link 1: $RID_C1 (copy $COPY_C1)"
echo "     link 2: $RID_C2 (copy $COPY_C2)"
[[ "$RID_C1" != "$RID_C2" && "$COPY_C1" == "$COPY_C2" ]] \
  || { echo "expected two links sharing one copy" >&2; exit 1; }
echo "     -> two distinct links, ONE shared copy"
curl -fsS "$BASE/healthz" | print_capacity
RESERVED_C="$(curl -fsS "$BASE/healthz" | python3 -c 'import json,sys; print(json.load(sys.stdin)["capacity"]["reserved_bytes"])')"
[[ "$RESERVED_C" == "8388608" ]] || { echo "expected 8388608 reserved (one copy), got $RESERVED_C" >&2; exit 1; }
echo "     -> only one copy's bytes (8 MiB) reserved for two links"

echo "[15] copy view: one copy, two links:"
curl -fsS "$BASE/api/copies/$COPY_C1" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("     copy=%s status=%s links=%d downloads=%d" % (d["copy_id"][:8], d["status"], d["link_count"], d["download_count"]))'

echo "[16] both links download the same verified bytes:"
curl -fsS -o "$WORK_FILE" "$BASE/api/retrievals/$RID_C1/download"
[[ "$(sha256sum "$WORK_FILE" | awk '{print $1}')" == "$(manifest_digest cam-gate-03-20261206-1000)" ]] \
  && echo "     link 1 checksum OK" || { echo "link 1 mismatch" >&2; exit 1; }
curl -fsS -o "$WORK_FILE" "$BASE/api/retrievals/$RID_C2/download"
[[ "$(sha256sum "$WORK_FILE" | awk '{print $1}')" == "$(manifest_digest cam-gate-03-20261206-1000)" ]] \
  && echo "     link 2 checksum OK" || { echo "link 2 mismatch" >&2; exit 1; }

echo "[17] release link 1 -> it returns 410 at once; link 2 keeps working:"
curl -fsS -X DELETE "$BASE/api/retrievals/$RID_C1" >/dev/null
CODE_C1="$(curl -sS -o "$EXPIRED_BODY" -w '%{http_code}' "$BASE/api/retrievals/$RID_C1/download")"
echo "     link 1 after release: HTTP $CODE_C1"
[[ "$CODE_C1" == "410" ]] || { echo "expected 410, got $CODE_C1" >&2; exit 1; }
curl -fsS -o "$WORK_FILE" "$BASE/api/retrievals/$RID_C2/download" \
  && echo "     link 2 still downloads OK"
curl -fsS "$BASE/healthz" | print_capacity

echo "[18] release link 2 (last one) -> copy reclaimed, quota returned:"
curl -fsS -X DELETE "$BASE/api/retrievals/$RID_C2" >/dev/null
for i in $(seq 1 50); do
  ST="$(curl -fsS "$BASE/api/copies/$COPY_C1" | jget status)"
  [[ "$ST" == "deleted" ]] && break
  sleep 0.1
done
echo "     copy status: $ST"
[[ "$ST" == "deleted" ]] || { echo "copy not reclaimed" >&2; exit 1; }
curl -fsS "$BASE/healthz" | print_capacity

echo; echo "=============================================================="
echo " Demo finished: expiry+active-download, capacity and shared-copy"
echo " scenarios all behaved as specified."
echo "=============================================================="
