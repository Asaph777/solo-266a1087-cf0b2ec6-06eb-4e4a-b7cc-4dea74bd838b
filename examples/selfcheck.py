#!/usr/bin/env python3
"""End-to-end acceptance self-check for the Cold-to-Hot Retrieval API.

This script is deliberately self-contained (Python standard library only for
HTTP): it builds an isolated cold store with a size/sha256 manifest (including
a corrupt entry), starts a real ``uvicorn`` subprocess on a free port with a
small shared capacity, and verifies the required accident-triage behaviours:

  1. checksum validation failure -> HTTP 422 and no temp files left behind;
  2. retrieval -> byte-accurate download -> same link reusable;
  3. shared byte cap -> HTTP 507 while existing retrievals still download,
     and space is returned after release so a new retrieval fits;
  4. a download that is still in progress when its TTL expires:
       - expiry rejects a NEW download (410);
       - the in-flight download is allowed to finish byte-for-byte;
       - the hot copy is deleted only afterwards and quota is returned.

Run:
    python3 examples/selfcheck.py
    SELFCHECK_KEEP=1 python3 examples/selfcheck.py   # keep temp data + logs

Exit code is non-zero if any assertion fails.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import make_samples  # noqa: E402  (our own generator, trusted repo code)

MiB = 1024 * 1024

CHECK_RESULTS: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    CHECK_RESULTS.append((name, bool(condition), detail))
    marker = "PASS" if condition else "FAIL"
    print(f"[{marker}] {name}" + (f" :: {detail}" if detail and not condition else ""))
    return bool(condition)


def spec(video_id: str, rel_path: str, size: int, seed: int) -> dict:
    return {
        "video_id": video_id,
        "path": rel_path,
        "size_bytes": size,
        "seed": seed,
        "camera": f"自检摄像头-{video_id}",
        "location": "selfcheck",
        "recorded_at": "2026-12-06T12:00:00+08:00",
        "duration_seconds": 600,
        "note": "self-check deterministic sample",
    }


def free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def http_request(base: str, method: str, path: str, body: dict | None = None,
                 timeout: float = 30.0):
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
            headers_out = dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        status = exc.code
        headers_out = dict(exc.headers.items()) if exc.headers else {}
    try:
        parsed = json.loads(raw.decode("utf-8")) if raw else None
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = None
    return SimpleNamespace(status=status, json=parsed, raw=raw, headers=headers_out)


def wait_health(base: str, timeout: float = 30.0) -> dict:
    deadline = time.monotonic() + timeout
    last_error = None
    while time.monotonic() < deadline:
        try:
            resp = http_request(base, "GET", "/healthz", timeout=3)
            if resp.status == 200 and resp.json and resp.json.get("status") == "ok":
                return resp.json
        except Exception as exc:  # server still starting
            last_error = exc
        time.sleep(0.25)
    raise RuntimeError(f"server did not become healthy: {last_error}")


def header_get(headers: dict, name: str, default=None):
    """Case-insensitive header lookup (ASGI servers may normalize casing)."""
    wanted = name.lower()
    for key, value in headers.items():
        if key.lower() == wanted:
            return value
    return default


def download_bytes(base: str, path: str) -> tuple[bytes, dict]:
    resp = http_request(base, "GET", path, timeout=60)
    if resp.status != 200:
        raise AssertionError(f"download {path} failed: {resp.status} {resp.raw[:300]!r}")
    return resp.raw, resp.headers


def poll_status(base: str, rid: str, expected: str, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        resp = http_request(base, "GET", f"/api/retrievals/{rid}")
        last = resp.json
        if last and last.get("status") == expected:
            return last
        time.sleep(0.1)
    raise AssertionError(f"retrieval {rid} did not reach status {expected}; last={last}")


def start_server(work: Path):
    port = free_port()
    env = os.environ.copy()
    env.update({
        "COLD_DIR": str(work / "cold"),
        "HOT_DIR": str(work / "hot"),
        "HOT_CAPACITY_BYTES": str(12 * MiB),
        "TTL_MIN_SECONDS": "1",
        "TTL_MAX_SECONDS": "3600",
        "REAP_INTERVAL_SECONDS": "0.2",
        "COPY_CHUNK_SIZE": str(256 * 1024),
        "DOWNLOAD_CHUNK_SIZE": str(128 * 1024),
        "LOG_LEVEL": "INFO",
    })
    log_handle = (work / "server.log").open("wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO_ROOT), env=env,
        stdout=log_handle, stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        health = wait_health(base)
    except Exception:
        proc.terminate()
        proc.wait(timeout=10)
        log_handle.flush()
        print((work / "server.log").read_text(errors="replace")[-4000:])
        raise
    return proc, base, log_handle, health


def build_fixture_store(work: Path) -> dict:
    cold = work / "cold"
    specs = [
        spec("small", "videos/small.mp4", 1 * MiB, 101),
        spec("cap-a", "videos/cap-a.mp4", 3 * MiB, 201),
        spec("cap-b", "videos/cap-b.mp4", 6 * MiB, 202),
        spec("long", "videos/long.mp4", 8 * MiB, 301),
        spec("bad", "videos/bad.mp4", 1 * MiB, 401),
    ]
    manifest = make_samples.build_cold_store(cold, specs, force=True)
    # Tamper the manifest digest for the corrupt entry (simulates bad summary).
    manifest_path = cold / "manifest.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    for entry in data["videos"]:
        if entry["video_id"] == "bad":
            entry["sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def main() -> int:
    keep = bool(os.environ.get("SELFCHECK_KEEP"))
    work = Path(tempfile.mkdtemp(prefix="retrieval-selfcheck-"))
    print(f"self-check workspace: {work}")
    proc = None
    log_handle = None
    try:
        manifest = build_fixture_store(work)
        digests = {v["video_id"]: v["sha256"] for v in manifest["videos"]}
        sizes = {v["video_id"]: v["size_bytes"] for v in manifest["videos"]}

        proc, base, log_handle, health = start_server(work)
        hot = work / "hot"
        print(f"server started at {base}")
        check("healthz ok with 12MiB cap",
              health["status"] == "ok" and health["capacity"]["limit_bytes"] == 12 * MiB,
              str(health.get("capacity")))

        # ------------------------------------------------------------- 1. list
        videos = http_request(base, "GET", "/api/videos")
        check("manifest lists 5 sample videos",
              videos.status == 200 and videos.json["count"] == 5,
              f"status={videos.status}")

        # ------------------------------------------------- 2. checksum failure
        bad = http_request(base, "POST", "/api/retrievals",
                           {"video_id": "bad", "ttl_seconds": 10})
        check("corrupt cold digest rejected with 422 checksum_mismatch",
              bad.status == 422 and bad.json and bad.json.get("error") == "checksum_mismatch",
              f"status={bad.status} body={bad.raw[:200]!r}")
        leftover = [p for p in hot.rglob("*") if p.is_file()] if hot.exists() else []
        check("failed validation leaves no temp/hot files", leftover == [],
              f"leftovers={[str(p) for p in leftover]}")

        # --------------------------------------------- 3. happy path + reuse
        created = http_request(base, "POST", "/api/retrievals",
                               {"video_id": "small", "ttl_seconds": 30})
        check("retrieval created (201)", created.status == 201 and created.json,
              f"status={created.status} body={created.raw[:200]!r}")
        small = created.json
        rid_small = small["retrieval_id"]
        check("link issued with future expiry and relative URL",
              small["status"] == "ready" and small["expires_in_seconds"] > 29
              and small["download_url"] == f"/api/retrievals/{rid_small}/download",
              str(small))

        data1, h1 = download_bytes(base, small["download_url"])
        check("first download byte-accurate (size+sha256)",
              len(data1) == sizes["small"]
              and hashlib.sha256(data1).hexdigest() == digests["small"]
              and header_get(h1, "Content-Length") == str(sizes["small"]),
              f"len={len(data1)} content-length={header_get(h1, 'Content-Length')}")
        data2, _ = download_bytes(base, small["download_url"])
        check("same link reusable and identical bytes",
              data2 == data1 and hashlib.sha256(data2).hexdigest() == digests["small"])
        detail = http_request(base, "GET", f"/api/retrievals/{rid_small}").json
        check("download count increments to 2, active back to 0",
              detail["download_count"] == 2 and detail["active_downloads"] == 0,
              str(detail))

        # Clean the small session so capacity sections start from zero.
        rel = http_request(base, "DELETE", f"/api/retrievals/{rid_small}")
        check("manual release deletes idle copy", rel.status == 200
              and rel.json["status"] == "deleted", f"status={rel.status}")
        health = http_request(base, "GET", "/healthz").json
        check("quota returned after release",
              health["capacity"]["reserved_bytes"] == 0, str(health["capacity"]))

        # ------------------------------------------------- 4. shared capacity
        ca = http_request(base, "POST", "/api/retrievals", {"video_id": "cap-a", "ttl_seconds": 60})
        cb = http_request(base, "POST", "/api/retrievals", {"video_id": "cap-b", "ttl_seconds": 60})
        ca2 = http_request(base, "POST", "/api/retrievals", {"video_id": "cap-a", "ttl_seconds": 60})
        check("3MiB+6MiB+3MiB reservations fill 12MiB cap",
              ca.status == 201 and cb.status == 201 and ca2.status == 201,
              f"{ca.status}/{cb.status}/{ca2.status}")
        rids_cap = [ca.json["retrieval_id"], cb.json["retrieval_id"], ca2.json["retrieval_id"]]

        cb2 = http_request(base, "POST", "/api/retrievals",
                            {"video_id": "cap-b", "ttl_seconds": 60})
        check("over-capacity concurrent retrieval rejected with 507",
              cb2.status == 507 and cb2.json.get("error") == "insufficient_capacity"
              and cb2.json["details"]["reserved_bytes"] == 12 * MiB
              and cb2.json["details"]["requested_bytes"] == 6 * MiB,
              f"status={cb2.status} body={cb2.raw[:300]!r}")

        part_files = list(hot.rglob("*.part"))
        session_dirs = [p for p in hot.iterdir() if p.is_dir()]
        check("temp files counted/named and only 3 session dirs exist",
              part_files == [] and sorted(p.name for p in session_dirs) == sorted(rids_cap),
              f"parts={part_files} dirs={[p.name for p in session_dirs]}")

        other, _ = download_bytes(base, f"/api/retrievals/{cb.json['retrieval_id']}/download")
        check("rejected request does not affect other videos (cap-b downloads)",
              hashlib.sha256(other).hexdigest() == digests["cap-b"]
              and len(other) == sizes["cap-b"])

        for rid in rids_cap:
            r = http_request(base, "DELETE", f"/api/retrievals/{rid}")
            assert r.status == 200, r.raw
        http_request(base, "POST", "/api/admin/reap")
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            hc = http_request(base, "GET", "/healthz").json
            if hc["capacity"]["reserved_bytes"] == 0:
                break
            time.sleep(0.1)
        check("all capacity-section copies reclaimed, quota zero",
              http_request(base, "GET", "/healthz").json["capacity"]["reserved_bytes"] == 0)
        check("hot root has no session directories left",
              [p for p in hot.iterdir() if p.is_dir()] == [])

        retry = http_request(base, "POST", "/api/retrievals",
                             {"video_id": "cap-b", "ttl_seconds": 60})
        check("space returned: previously blocked video can be retrieved again",
              retry.status == 201, f"status={retry.status} body={retry.raw[:200]!r}")
        http_request(base, "DELETE", f"/api/retrievals/{retry.json['retrieval_id']}")
        http_request(base, "POST", "/api/admin/reap")
        poll_status(base, retry.json["retrieval_id"], "deleted")

        # ----------------------------- 5. expiry while download is in progress
        long_created = http_request(base, "POST", "/api/retrievals",
                                    {"video_id": "long", "ttl_seconds": 2})
        check("long retrieval ready with 2s TTL", long_created.status == 201,
              f"status={long_created.status} body={long_created.raw[:200]!r}")
        rid_long = long_created.json["retrieval_id"]
        long_path = f"/api/retrievals/{rid_long}/download"
        final_hot_file = hot / rid_long / "long.mp4"

        # Open a real streaming download and read only the first chunk, then
        # keep the connection busy (slow reviewer client) past the TTL.
        req = urllib.request.Request(base + long_path, method="GET")
        slow_resp = urllib.request.urlopen(req, timeout=60)
        first = slow_resp.read(64 * 1024)
        check("slow download started and first chunk received", len(first) > 0, f"len={len(first)}")
        time.sleep(3.0)  # TTL=2s, reaper interval=0.2s -> definitely expired

        session_now = http_request(base, "GET", f"/api/retrievals/{rid_long}").json
        check("session shows expired while download active",
              session_now["expired"] is True
              and session_now["active_downloads"] == 1
              and session_now["status"] == "ready",
              str(session_now))

        reap = http_request(base, "POST", "/api/admin/reap").json
        check("reaper spares copy with active download",
              reap["deleted_count"] == 0
              and any(x["retrieval_id"] == rid_long for x in reap["still_active"]),
              json.dumps(reap, ensure_ascii=False))
        check("hot copy still on disk during active download", final_hot_file.exists())

        new_dl = http_request(base, "GET", long_path)
        check("expired link rejects NEW download with 410",
              new_dl.status == 410 and new_dl.json and new_dl.json.get("error") == "link_expired",
              f"status={new_dl.status}")

        # Finish the slow download and verify every byte.
        hasher = hashlib.sha256(first)
        total = len(first)
        while True:
            chunk = slow_resp.read(256 * 1024)
            if not chunk:
                break
            hasher.update(chunk)
            total += len(chunk)
        slow_resp.close()
        check("in-flight download completes after expiry with exact digest",
              total == sizes["long"] and hasher.hexdigest() == digests["long"],
              f"total={total} expected={sizes['long']} digest={hasher.hexdigest()[:16]}")

        final_session = poll_status(base, rid_long, "deleted", timeout=10)
        check("hot copy deleted only after download ended",
              final_session["status"] == "deleted"
              and final_session["deleted_at"] is not None
              and not (hot / rid_long).exists(),
              str(final_session))
        hc = http_request(base, "GET", "/healthz").json
        check("capacity fully returned after final deletion",
              hc["capacity"]["reserved_bytes"] == 0, str(hc["capacity"]))

        # ------------------------------------------------------------- summary
        passed = sum(1 for _, ok, _ in CHECK_RESULTS if ok)
        total_checks = len(CHECK_RESULTS)
        print(f"\nSelf-check: {passed}/{total_checks} assertions passed")
        if passed != total_checks:
            print("FAILED assertions:")
            for name, ok, detail in CHECK_RESULTS:
                if not ok:
                    print(f"  - {name} {detail}")
            print(f"workspace kept at: {work}")
            print(f"server log: {work / 'server.log'}")
            return 1
        print("ALL SELF-CHECKS PASSED")
        if not keep:
            shutil.rmtree(work, ignore_errors=True)
        else:
            print(f"workspace kept at: {work}")
        return 0
    except Exception as exc:
        print(f"SELF-CHECK HARNESS ERROR: {type(exc).__name__}: {exc}")
        import traceback
        traceback.print_exc()
        if log_handle is not None:
            log_handle.flush()
            log_path = work / "server.log"
            if log_path.exists():
                print("---- server.log tail ----")
                print(log_path.read_text(errors="replace")[-4000:])
        print(f"workspace kept at: {work}")
        return 2
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if log_handle is not None:
            log_handle.close()


if __name__ == "__main__":
    raise SystemExit(main())
