"""Happy-path API tests: manifest listing, retrieval, reusable download."""

from __future__ import annotations

import hashlib

from conftest import MiB, make_spec


def sha256_file(path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def test_health_reports_capacity(standard_stack):
    r = standard_stack.client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["capacity"]["limit_bytes"] == 6 * MiB
    assert body["capacity"]["reserved_bytes"] == 0


def test_list_and_get_videos(standard_stack):
    r = standard_stack.client.get("/api/videos")
    assert r.status_code == 200
    data = r.json()
    assert data["count"] == 2
    ids = {v["video_id"] for v in data["videos"]}
    assert ids == {"vid-a", "vid-b"}
    entry = data["videos"][0]
    assert len(entry["sha256"]) == 64
    assert entry["size_bytes"] > 0

    r2 = standard_stack.client.get("/api/videos/vid-a")
    assert r2.status_code == 200
    assert r2.json()["video_id"] == "vid-a"

    r3 = standard_stack.client.get("/api/videos/does-not-exist")
    assert r3.status_code == 404
    assert r3.json()["error"] == "video_not_found"


def test_create_retrieval_and_reusable_download(standard_stack):
    stack = standard_stack
    r = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 30})
    assert r.status_code == 201, r.text
    session = r.json()
    rid = session["retrieval_id"]
    assert len(rid) == 32
    assert session["status"] == "ready"
    assert session["expires_at"] and session["issued_at"]
    assert 29 < session["expires_in_seconds"] <= 30
    assert session["download_url"] == f"/api/retrievals/{rid}/download"
    assert session["download_url_absolute"].startswith("http://testserver")

    cold_file = stack.cold / stack.manifest["videos"][0]["path"]
    expected_digest = sha256_file(cold_file)
    expected_size = cold_file.stat().st_size

    # First download.
    d1 = stack.client.get(session["download_url"])
    assert d1.status_code == 200
    assert d1.headers["content-length"] == str(expected_size)
    assert d1.headers["x-content-sha256"] == expected_digest
    assert hashlib.sha256(d1.content).hexdigest() == expected_digest

    # The same link is reusable: second download returns identical bytes.
    d2 = stack.client.get(session["download_url"])
    assert d2.status_code == 200
    assert hashlib.sha256(d2.content).hexdigest() == expected_digest
    assert d1.content == d2.content

    detail = stack.client.get(f"/api/retrievals/{rid}").json()
    assert detail["download_count"] == 2
    assert detail["active_downloads"] == 0
    assert detail["expired"] is False

    # Capacity ledger now holds the reserved bytes.
    health = stack.client.get("/healthz").json()
    assert health["capacity"]["reserved_bytes"] == expected_size


def test_invalid_ttl_and_unknown_video(standard_stack):
    r = standard_stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 0})
    assert r.status_code == 422

    r = standard_stack.client.post(
        "/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 9_999_999}
    )
    assert r.status_code == 422

    r = standard_stack.client.post(
        "/api/retrievals", json={"video_id": "nope", "ttl_seconds": 10}
    )
    assert r.status_code == 404
    assert r.json()["error"] == "video_not_found"


def test_ttl_alias_accepted(standard_stack):
    r = standard_stack.client.post(
        "/api/retrievals", json={"video_id": "vid-a", "download_ttl_seconds": 12}
    )
    assert r.status_code == 201, r.text
    assert r.json()["ttl_seconds"] == 12

    # The prompt's wording "可下载时长" may be sent as duration_seconds.
    r2 = standard_stack.client.post(
        "/api/retrievals", json={"video_id": "vid-a", "duration_seconds": 7}
    )
    assert r2.status_code == 201, r2.text
    assert r2.json()["ttl_seconds"] == 7

    # Canonical field wins when several aliases are present.
    r3 = standard_stack.client.post(
        "/api/retrievals",
        json={"video_id": "vid-a", "ttl_seconds": 5, "duration_seconds": 9},
    )
    assert r3.status_code == 201, r3.text
    assert r3.json()["ttl_seconds"] == 5
