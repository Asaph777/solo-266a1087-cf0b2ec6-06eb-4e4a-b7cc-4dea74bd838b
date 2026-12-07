"""Expiry semantics: new downloads rejected, active downloads survive,
hot copies are deleted only after downloads end and quota is returned."""

from __future__ import annotations

import time

import pytest

from app.errors import LinkExpired
from conftest import MiB, make_spec


def _wait_until(predicate, timeout=8.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def test_background_reaper_deletes_expired_idle_copy(build_stack):
    specs = [make_spec("vid-a", "videos/a.mp4", 1 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=8 * MiB)

    r = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 1})
    assert r.status_code == 201, r.text
    rid = r.json()["retrieval_id"]
    copy_dir = stack.hot / r.json()["copy_id"]
    assert copy_dir.exists()

    # The background reaper (interval 0.05s) must delete after TTL expiry.
    assert _wait_until(lambda: stack.client.get(f"/api/retrievals/{rid}").json()["status"] == "deleted")
    assert not copy_dir.exists()
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 0


def test_expiry_rejects_new_download_but_keeps_active_one_until_finish(build_stack):
    specs = [make_spec("vid-a", "videos/a.mp4", 1 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=8 * MiB)
    manager = stack.manager

    r = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 1})
    rid = r.json()["retrieval_id"]
    copy_id = r.json()["copy_id"]
    copy_dir = stack.hot / copy_id

    # Simulate a download admitted just before expiry and still in progress.
    session = manager.admit_download(rid)
    assert session.active_downloads == 1

    # Wait past the 1s TTL.
    time.sleep(1.3)
    assert session.is_expired()

    # Reap must NOT delete while the download is active.
    report = manager.reap_once().to_dict()
    assert report["deleted_count"] == 0
    assert any(x["copy_id"] == copy_id and x["active_downloads"] == 1
               for x in report["still_active"])
    assert copy_dir.exists()

    # New downloads on the expired link are refused at the manager boundary...
    with pytest.raises(LinkExpired):
        manager.admit_download(rid)
    # ...and over HTTP the client gets 410.
    resp = stack.client.get(f"/api/retrievals/{rid}/download")
    assert resp.status_code == 410
    assert resp.json()["error"] == "link_expired"

    # Status API shows the expired session with one active download.
    detail = stack.client.get(f"/api/retrievals/{rid}").json()
    assert detail["expired"] is True
    assert detail["active_downloads"] == 1
    assert detail["status"] == "ready"

    # The in-progress download finishes -> cleanup is triggered and space returns.
    manager.download_finished(rid)
    assert _wait_until(
        lambda: stack.client.get(f"/api/retrievals/{rid}").json()["status"] == "deleted"
    )
    assert not copy_dir.exists()
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 0

    # A late download after reclamation is still reported as an expired link.
    gone = stack.client.get(f"/api/retrievals/{rid}/download")
    assert gone.status_code == 410
    assert gone.json()["error"] == "link_expired"

    # A truly unknown id remains 404.
    missing = stack.client.get("/api/retrievals/no-such-id/download")
    assert missing.status_code == 404


def test_admin_reap_endpoint(build_stack):
    specs = [make_spec("vid-a", "videos/a.mp4", 1 * MiB, 11)]
    # Disable the periodic reaper so this test exercises the explicit endpoint.
    stack = build_stack(
        specs=specs, capacity_bytes=8 * MiB,
        env_overrides={"REAP_INTERVAL_SECONDS": "3600"},
    )
    r = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 1})
    rid = r.json()["retrieval_id"]
    copy_id = r.json()["copy_id"]
    time.sleep(1.2)

    resp = stack.client.post("/api/admin/reap")
    assert resp.status_code == 200
    body = resp.json()
    assert body["deleted_count"] == 1
    assert body["deleted"][0]["copy_id"] == copy_id
    assert body["deleted"][0]["released_bytes"] == 1 * MiB

    detail = stack.client.get(f"/api/retrievals/{rid}").json()
    assert detail["status"] == "deleted"
    assert detail["deleted_at"] is not None
