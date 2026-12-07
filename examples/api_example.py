#!/usr/bin/env python3
"""Runnable API example for the Cold-to-Hot Retrieval service.

Talks to an already running server (e.g. ``docker compose up --build``) using
only the Python standard library.  It walks through the full happy path and the
expiry rule:

  1. wait for /healthz and list the cold manifest (size + sha256);
  2. request a retrieval with a downloadable TTL;
  3. download the reusable link twice and verify bytes against the manifest;
  4. wait for the TTL to elapse and confirm new downloads are rejected (410);
  5. wait for the background reaper to delete the hot copy and return quota.

Usage:
    python3 examples/api_example.py
    BASE_URL=http://127.0.0.1:8000 VIDEO_ID=cam-gate-03-20261206-1000 \
        TTL_SECONDS=8 python3 examples/api_example.py

Arguments (all optional, environment overrides):
    --base-url URL   default http://127.0.0.1:8000
    --video ID       default first video in the manifest
    --ttl SECONDS    default 12
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path


def call(base: str, method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, dict(resp.headers), raw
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


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--base-url", default=os.environ.get("BASE_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--video", default=os.environ.get("VIDEO_ID"))
    parser.add_argument("--ttl", type=int, default=int(os.environ.get("TTL_SECONDS", "12")))
    args = parser.parse_args()
    base = args.base_url.rstrip("/")

    print(f"==> Connecting to {base}")
    health = wait_health(base)
    cap = health["capacity"]
    print(f"    health ok; hot quota={cap['limit_bytes']} bytes, "
          f"reserved={cap['reserved_bytes']} bytes")

    status, videos_doc = json_call(base, "GET", "/api/videos")
    if status != 200:
        print(f"!! cannot list videos: {status} {videos_doc}")
        return 1
    videos = videos_doc["videos"]
    print(f"==> Cold manifest: {videos_doc['count']} recordings "
          f"(generated {videos_doc.get('manifest_generated_at')})")
    for v in videos:
        print(f"    - {v['video_id']:<32} {v['size_bytes']:>9,} B  sha256={v['sha256'][:20]}...")

    video_id = args.video or videos[0]["video_id"]
    entry = next((v for v in videos if v["video_id"] == video_id), None)
    if entry is None:
        print(f"!! video {video_id!r} not in manifest; choose one of: "
              f"{[v['video_id'] for v in videos]}")
        return 1
    print(f"==> Request retrieval for {video_id} with ttl_seconds={args.ttl}")

    status, retrieval = json_call(base, "POST", "/api/retrievals",
                                  {"video_id": video_id, "ttl_seconds": args.ttl})
    if status != 201:
        print(f"!! retrieval failed: HTTP {status}: {json.dumps(retrieval, ensure_ascii=False, indent=2)}")
        return 1
    rid = retrieval["retrieval_id"]
    link = retrieval["download_url_absolute"] or (base + retrieval["download_url"])
    print(f"    retrieval_id = {rid}")
    print(f"    status       = {retrieval['status']}")
    print(f"    issued_at    = {retrieval['issued_at']}")
    print(f"    expires_at   = {retrieval['expires_at']}  (timer starts now)")
    print(f"    download URL = {link}  (reusable until expiry)")

    out_dir = Path(tempfile.mkdtemp(prefix="retrieval-example-"))
    for attempt in (1, 2):
        status, headers, data = call(base, "GET", retrieval["download_url"])
        if status != 200:
            print(f"!! download #{attempt} failed: HTTP {status} {data[:200]!r}")
            return 1
        digest = sha256_bytes(data)
        ok_size = len(data) == entry["size_bytes"]
        ok_digest = digest == entry["sha256"]
        out_file = out_dir / f"{rid}-download{attempt}.mp4"
        out_file.write_bytes(data)
        print(f"==> Download #{attempt}: {len(data):,} bytes -> {out_file}")
        print(f"    size check   : {'OK' if ok_size else 'MISMATCH'} "
              f"(manifest {entry['size_bytes']})")
        print(f"    sha256 check : {'OK' if ok_digest else 'MISMATCH'} {digest[:24]}...")
        if not (ok_size and ok_digest):
            return 1

    print(f"==> Waiting {args.ttl + 2}s for link expiry...")
    time.sleep(args.ttl + 2)

    status, _headers, raw = call(base, "GET", retrieval["download_url"])
    print(f"==> Download after expiry -> HTTP {status} "
          f"({json.loads(raw).get('error') if raw else 'no body'})")
    if status != 410:
        print("!! expected 410 link_expired after TTL")
        return 1

    print("==> Waiting for background reaper to delete the hot copy...")
    deadline = time.monotonic() + 15
    final = None
    while time.monotonic() < deadline:
        status, doc = json_call(base, "GET", f"/api/retrievals/{rid}")
        final = doc
        if doc.get("status") == "deleted":
            break
        time.sleep(0.5)
    print(f"    final status = {final.get('status')} at {final.get('deleted_at')} "
          f"(released {final.get('released_bytes'):,} bytes)")
    health = json_call(base, "GET", "/healthz")[1]
    print(f"    hot quota now reserved={health['capacity']['reserved_bytes']} / "
          f"limit={health['capacity']['limit_bytes']} bytes")
    if final.get("status") != "deleted":
        print("!! hot copy was not reclaimed in time")
        return 1

    print("\nExample completed: validation -> reusable verified link -> expiry rejection -> reclamation.")
    print(f"Downloaded sample copies kept in: {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
