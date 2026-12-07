#!/usr/bin/env python3
"""Shared-copy API example: many download links, ONE hot copy.

Demonstrates the copy-sharing behaviour of POST /api/retrievals against an
already running service (e.g. ``docker compose up --build``), using only the
Python standard library:

  1. two reviewers request the SAME recording with different link TTLs;
  2. both get their own download link, but the hot disk holds exactly one
     copy and reserves exactly one copy's bytes (see /healthz and /api/copies);
  3. both links download the same verified bytes;
  4. releasing one link kills only that link (410) — the copy and the other
     link keep working;
  5. releasing the last link reclaims the copy and returns the quota.

Usage:
    python3 examples/shared_copy_example.py
    BASE_URL=http://127.0.0.1:8000 VIDEO_ID=cam-gate-03-20261206-1000 \
        TTL_A=30 TTL_B=15 python3 examples/shared_copy_example.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers) if exc.headers else {}, exc.read()


def json_call(base, method, path, body=None):
    status, _headers, raw = call(base, method, path, body)
    try:
        return status, json.loads(raw.decode())
    except (json.JSONDecodeError, UnicodeDecodeError):
        return status, {"_raw": raw.decode(errors="replace")}


def wait_health(base: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status, body = json_call(base, "GET", "/healthz")
        if status == 200 and body.get("status") == "ok":
            return body
        time.sleep(0.5)
    raise SystemExit(f"service at {base} is not healthy; start it with `docker compose up --build`")


def reserved(base) -> int:
    return json_call(base, "GET", "/healthz")[1]["capacity"]["reserved_bytes"]


def header_get(headers: dict, name: str, default="?"):
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return default


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--video", default=os.environ.get("VIDEO_ID"))
    parser.add_argument("--ttl-a", type=int, default=int(os.environ.get("TTL_A", "30")))
    parser.add_argument("--ttl-b", type=int, default=int(os.environ.get("TTL_B", "15")))
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    print(f"==> Connecting to {base}")
    health = wait_health(base)
    cap = health["capacity"]
    print(f"    health ok; hot quota limit={cap['limit_bytes']:,} B, "
          f"reserved={cap['reserved_bytes']:,} B, hot_copies={health.get('hot_copies')}")

    status, videos_doc = json_call(base, "GET", "/api/videos")
    if status != 200 or not videos_doc.get("videos"):
        print(f"!! cannot list videos: {status} {videos_doc}")
        return 1
    video_id = args.video or videos_doc["videos"][0]["video_id"]
    entry = next((v for v in videos_doc["videos"] if v["video_id"] == video_id), None)
    if entry is None:
        print(f"!! video {video_id!r} not in manifest")
        return 1
    size = entry["size_bytes"]

    print(f"==> Two reviewers request {video_id} "
          f"(ttl {args.ttl_a}s / {args.ttl_b}s); the recording is {size:,} B")
    links = []
    for ttl in (args.ttl_a, args.ttl_b):
        status, doc = json_call(base, "POST", "/api/retrievals",
                                {"video_id": video_id, "ttl_seconds": ttl})
        if status != 201:
            print(f"!! retrieval failed: HTTP {status}: {json.dumps(doc, ensure_ascii=False)}")
            return 1
        links.append(doc)
    a, b = links

    print("\n[1] two links issued, one shared copy")
    print(f"    link A: retrieval={a['retrieval_id']}  copy={a['copy_id']}  ttl={a['ttl_seconds']}s")
    print(f"    link B: retrieval={b['retrieval_id']}  copy={b['copy_id']}  ttl={b['ttl_seconds']}s")
    if a["retrieval_id"] == b["retrieval_id"] or a["copy_id"] != b["copy_id"]:
        print("!! expected two distinct links sharing one copy_id")
        return 1
    now_reserved = reserved(base)
    print(f"    hot quota reserved = {now_reserved:,} B "
          f"(one copy of {size:,} B, NOT {2 * size:,} B)")
    if now_reserved != size:
        print("!! expected exactly one copy's bytes reserved")
        return 1

    status, copy_doc = json_call(base, "GET", f"/api/copies/{a['copy_id']}")
    print(f"    /api/copies/{a['copy_id'][:8]}…: status={copy_doc['status']} "
          f"links={copy_doc['link_count']} downloads={copy_doc['download_count']}")
    if copy_doc["link_count"] != 2:
        print("!! copy should report two attached links")
        return 1

    print("\n[2] both links download the same verified bytes")
    for name, link in (("A", a), ("B", b)):
        status, headers, data = call(base, "GET", link["download_url"])
        digest = hashlib.sha256(data).hexdigest()
        ok = status == 200 and digest == entry["sha256"] and len(data) == size
        print(f"    link {name}: HTTP {status}, {len(data):,} B, "
              f"sha256 {'OK' if digest == entry['sha256'] else 'MISMATCH'}, "
              f"X-Copy-Id={header_get(headers, 'X-Copy-Id')[:8]}…")
        if not ok:
            return 1

    print("\n[3] release link A -> only A expires; copy and link B keep working")
    status, _ = json_call(base, "DELETE", f"/api/retrievals/{a['retrieval_id']}")
    status_a, _, raw_a = call(base, "GET", a["download_url"])
    err_a = json.loads(raw_a).get("error") if raw_a else None
    status_b, _, data_b = call(base, "GET", b["download_url"])
    ok_b = status_b == 200 and hashlib.sha256(data_b).hexdigest() == entry["sha256"]
    print(f"    link A after release: HTTP {status_a} ({err_a})")
    print(f"    link B still downloads: HTTP {status_b}, sha256 {'OK' if ok_b else 'MISMATCH'}")
    print(f"    hot quota reserved = {reserved(base):,} B (copy still alive)")
    if status_a != 410 or not ok_b or reserved(base) != size:
        print("!! expected A=410, B=200 and the copy's quota still reserved")
        return 1

    print("\n[4] release link B (the last one) -> copy reclaimed, quota returned")
    json_call(base, "DELETE", f"/api/retrievals/{b['retrieval_id']}")
    deadline = time.monotonic() + 15
    final = {}
    while time.monotonic() < deadline:
        status, final = json_call(base, "GET", f"/api/copies/{a['copy_id']}")
        if final.get("status") == "deleted":
            break
        time.sleep(0.3)
    print(f"    copy status = {final.get('status')} at {final.get('deleted_at')}")
    print(f"    hot quota reserved = {reserved(base):,} B")
    if final.get("status") != "deleted" or reserved(base) != 0:
        print("!! copy was not reclaimed after the last link expired")
        return 1

    print("\nShared-copy example completed: 2 links -> 1 hot copy -> 1 copy's quota,")
    print("independent link expiry, reclamation after the last link.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
