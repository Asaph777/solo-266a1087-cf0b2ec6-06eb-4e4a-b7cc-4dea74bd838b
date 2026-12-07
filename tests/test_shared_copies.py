"""Shared-copy behaviour: one hot copy serves many independently-timed links.

Covers: reuse of a verified copy, sharing of an in-flight retrieval, failure
propagation to all waiters + retry, independent per-link expiry/release,
deletion only after every link expired and downloads finished, and the
"old copy is being deleted" window (wait for it, or fetch another copy when
capacity allows) without blocking other videos.
"""

from __future__ import annotations

import hashlib
import threading
import time

import pytest

from app import sessions as sessions_mod
from app.errors import ChecksumMismatch
from conftest import MiB, make_spec


def _wait_until(predicate, timeout=8.0, interval=0.05):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_two_requests_share_one_verified_copy(build_stack):
    specs = [make_spec("vid-a", "videos/a.mp4", 2 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=8 * MiB)
    expected = (stack.cold / "videos" / "a.mp4").read_bytes()

    r1 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 60})
    r2 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 30})
    assert r1.status_code == 201 and r2.status_code == 201
    l1, l2 = r1.json(), r2.json()

    # Two distinct links, one shared copy, one copy's worth of quota.
    assert l1["retrieval_id"] != l2["retrieval_id"]
    assert l1["copy_id"] == l2["copy_id"]
    assert l1["ttl_seconds"] == 60 and l2["ttl_seconds"] == 30
    assert l2["links_on_copy"] == 2
    health = stack.client.get("/healthz").json()
    assert health["capacity"]["reserved_bytes"] == 2 * MiB
    assert health["capacity"]["reservation_count"] == 1
    copy_dirs = [p for p in stack.hot.iterdir() if p.is_dir()]
    assert [p.name for p in copy_dirs] == [l1["copy_id"]]

    # The copies endpoint shows one copy with both links attached.
    copies = stack.client.get("/api/copies").json()
    assert copies["count"] == 1
    copy_doc = copies["copies"][0]
    assert copy_doc["copy_id"] == l1["copy_id"]
    assert copy_doc["link_count"] == 2
    assert sorted(copy_doc["links"]) == sorted([l1["retrieval_id"], l2["retrieval_id"]])
    same = stack.client.get(f"/api/copies/{l1['copy_id']}").json()
    assert same["copy_id"] == l1["copy_id"]
    missing = stack.client.get("/api/copies/no-such-copy")
    assert missing.status_code == 404
    assert missing.json()["error"] == "copy_not_found"

    # Both links serve the same verified bytes; counters are per link and
    # aggregated on the copy.
    for link in (l1, l1, l2):
        d = stack.client.get(link["download_url"])
        assert d.status_code == 200
        assert d.content == expected
        assert d.headers["x-copy-id"] == l1["copy_id"]
    d1 = stack.client.get(f"/api/retrievals/{l1['retrieval_id']}").json()
    d2 = stack.client.get(f"/api/retrievals/{l2['retrieval_id']}").json()
    assert (d1["download_count"], d2["download_count"]) == (2, 1)
    assert stack.client.get(f"/api/copies/{l1['copy_id']}").json()["download_count"] == 3


def test_concurrent_requests_share_inflight_copy(build_stack, monkeypatch):
    """Concurrent requests for the same recording share ONE cold->hot copy:
    one reservation, one cold verification, one transfer; every request gets
    its own link issued when the shared copy becomes ready."""
    specs = [make_spec("vid-a", "videos/a.mp4", 2 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=8 * MiB)
    manager = stack.manager

    started = threading.Event()
    proceed = threading.Event()
    original_copy = sessions_mod.copy_verified
    verify_calls = []
    original_verify = sessions_mod.verify_cold_entry

    def slow_copy(src, dst_tmp, expected_size, expected_sha, chunk_size=None, progress=None):
        started.set()
        assert proceed.wait(15), "slow copy was never released"
        return original_copy(src, dst_tmp, expected_size, expected_sha,
                             chunk_size=chunk_size, progress=progress)

    def counting_verify(*args, **kwargs):
        verify_calls.append(1)
        return original_verify(*args, **kwargs)

    monkeypatch.setattr(sessions_mod, "copy_verified", slow_copy)
    monkeypatch.setattr(sessions_mod, "verify_cold_entry", counting_verify)

    results: dict[str, object] = {}
    errors: dict[str, BaseException] = {}

    def worker(name: str):
        try:
            results[name] = manager.start_retrieval("vid-a", 30)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors[name] = exc

    # First request becomes the producer and blocks inside the gated copy.
    t1 = threading.Thread(target=worker, args=("w1",), daemon=True)
    t1.start()
    assert started.wait(15), "copy did not start"
    assert _wait_until(lambda: len(manager.list_copies()) == 1)
    copy = manager.list_copies()[0]
    assert copy.status == "copying"
    # The full reservation is held while the temp file is still growing.
    assert manager.capacity.reserved_bytes() == 2 * MiB

    # Two more requests attach to the in-flight copy and wait on it.
    threads = [threading.Thread(target=worker, args=(f"w{i}",), daemon=True)
               for i in (2, 3)]
    for t in threads:
        t.start()
    assert _wait_until(lambda: len(copy.links) == 3)
    # Still exactly one copy and one reservation for three requests.
    assert len(manager.list_copies()) == 1
    assert manager.capacity.reserved_bytes() == 2 * MiB

    proceed.set()
    for t in [t1, *threads]:
        t.join(15)
        assert not t.is_alive()
    assert not errors, errors
    links = list(results.values())
    assert len(links) == 3
    assert {link.copy_id for link in links} == {copy.id}
    assert len({link.id for link in links}) == 3
    assert all(link.status == "ready" for link in links)
    # All links were issued when the shared copy became ready: their TTL
    # clocks started (nearly) together, not when each request arrived.
    expiries = [link.expires_monotonic for link in links]
    assert max(expiries) - min(expiries) < 1.0
    # The cold bytes were fully verified exactly once for the shared copy.
    assert len(verify_calls) == 1
    assert copy.status == "ready"

    # Every link downloads the verified bytes.
    expected = (stack.cold / "videos" / "a.mp4").read_bytes()
    for link in links:
        d = stack.client.get(f"/api/retrievals/{link.id}/download")
        assert d.status_code == 200
        assert d.content == expected


def test_copy_failure_propagates_to_all_waiters_and_allows_retry(build_stack, monkeypatch):
    """If the shared retrieval fails, every waiter gets the same error; a
    later request starts a fresh copy (retry)."""
    specs = [make_spec("vid-a", "videos/a.mp4", 1 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=4 * MiB)
    manager = stack.manager

    started = threading.Event()
    proceed = threading.Event()
    original_copy = sessions_mod.copy_verified

    def gated_fail(*args, **kwargs):
        started.set()
        assert proceed.wait(15), "failing copy was never released"
        raise ChecksumMismatch("copied payload sha256 mismatch during cold->hot copy",
                               details={"field": "sha256"})

    monkeypatch.setattr(sessions_mod, "copy_verified", gated_fail)

    errors: dict[str, BaseException] = {}

    def worker(name: str):
        try:
            manager.start_retrieval("vid-a", 30)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            errors[name] = exc

    t1 = threading.Thread(target=worker, args=("w1",), daemon=True)
    t1.start()
    assert started.wait(15)
    assert _wait_until(lambda: len(manager.list_copies()) == 1)
    copy = manager.list_copies()[0]

    threads = [threading.Thread(target=worker, args=(f"w{i}",), daemon=True)
               for i in (2, 3)]
    for t in threads:
        t.start()
    assert _wait_until(lambda: len(copy.links) == 3)

    proceed.set()
    for t in [t1, *threads]:
        t.join(15)
        assert not t.is_alive()

    # Producer and both waiters all received the checksum failure.
    assert len(errors) == 3
    assert all(isinstance(exc, ChecksumMismatch) for exc in errors.values())
    assert copy.status == "failed"
    assert all(link.status == "failed" for link in copy.links)
    # Quota released, no files left behind.
    assert manager.capacity.reserved_bytes() == 0
    assert [p for p in stack.hot.rglob("*") if p.is_file()] == []

    # Retry: with the copy fixed, a fresh request succeeds with a new copy.
    monkeypatch.setattr(sessions_mod, "copy_verified", original_copy)
    link = manager.start_retrieval("vid-a", 30)
    assert link.status == "ready"
    assert link.copy_id != copy.id
    assert manager.capacity.reserved_bytes() == 1 * MiB


def test_links_expire_independently_and_copy_dies_after_last_link(build_stack):
    specs = [make_spec("vid-a", "videos/a.mp4", 1 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=4 * MiB)
    expected = (stack.cold / "videos" / "a.mp4").read_bytes()

    l1 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 1}).json()
    l2 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 60}).json()
    assert l1["copy_id"] == l2["copy_id"]
    copy_id = l1["copy_id"]

    time.sleep(1.3)
    # Link 1 expired: new downloads on it are rejected immediately...
    d1 = stack.client.get(l1["download_url"])
    assert d1.status_code == 410 and d1.json()["error"] == "link_expired"
    # ...while link 2 on the same copy keeps working.
    d2 = stack.client.get(l2["download_url"])
    assert d2.status_code == 200 and d2.content == expected

    # The copy survives: not every link has expired yet.
    report = stack.client.post("/api/admin/reap").json()
    assert report["deleted_count"] == 0
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 1 * MiB
    copy_doc = stack.client.get(f"/api/copies/{copy_id}").json()
    assert copy_doc["status"] == "ready"
    assert copy_doc["live_link_count"] == 1

    # Expire the last link -> the copy is reclaimed and quota returned.
    assert stack.client.delete(f"/api/retrievals/{l2['retrieval_id']}").status_code == 200
    assert _wait_until(
        lambda: stack.client.get(f"/api/copies/{copy_id}").json()["status"] == "deleted"
    )
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 0
    assert not (stack.hot / copy_id).exists()
    gone = stack.client.get(l2["download_url"])
    assert gone.status_code == 410


def test_release_one_link_rejects_it_immediately_but_copy_survives(build_stack):
    specs = [make_spec("vid-a", "videos/a.mp4", 1 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=4 * MiB)
    expected = (stack.cold / "videos" / "a.mp4").read_bytes()

    l1 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 60}).json()
    l2 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 60}).json()
    copy_id = l1["copy_id"]

    # Releasing link 1 makes it reject new downloads at once...
    rel = stack.client.delete(f"/api/retrievals/{l1['retrieval_id']}")
    assert rel.status_code == 200
    assert rel.json()["expired"] is True
    d1 = stack.client.get(l1["download_url"])
    assert d1.status_code == 410 and d1.json()["error"] == "link_expired"
    # ...while the shared copy and link 2 are unaffected.
    d2 = stack.client.get(l2["download_url"])
    assert d2.status_code == 200 and d2.content == expected
    copy_doc = stack.client.get(f"/api/copies/{copy_id}").json()
    assert copy_doc["status"] == "ready"
    assert copy_doc["live_link_count"] == 1
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 1 * MiB

    # Releasing the last link reclaims the copy.
    assert stack.client.delete(f"/api/retrievals/{l2['retrieval_id']}").status_code == 200
    assert _wait_until(
        lambda: stack.client.get(f"/api/copies/{copy_id}").json()["status"] == "deleted"
    )
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 0


def _block_rmtree_for(monkeypatch, target_dir, started: threading.Event,
                      proceed: threading.Event):
    """Block shutil.rmtree only for ``target_dir`` (the copy being deleted)."""
    import shutil

    original = shutil.rmtree

    def gated(path, *args, **kwargs):
        from pathlib import Path

        if Path(path) == target_dir:
            started.set()
            assert proceed.wait(15), "blocked rmtree was never released"
        return original(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", gated)
    return original


def test_new_request_waits_for_deleting_copy_when_no_headroom(build_stack, monkeypatch):
    """Hot disk fits exactly one copy of the recording.  The old copy started
    deleting, so the new request waits for the deletion to free the quota;
    other videos are served normally during the wait."""
    specs = [
        make_spec("vid-a", "videos/a.mp4", 4 * MiB, 11),
        make_spec("vid-b", "videos/b.mp4", 1 * MiB, 22),
    ]
    # Disable the periodic reaper: the test drives reap_once() itself.
    stack = build_stack(specs=specs, capacity_bytes=5 * MiB,
                        env_overrides={"REAP_INTERVAL_SECONDS": "3600"})
    manager = stack.manager

    link_a = manager.start_retrieval("vid-a", 1)
    copy_a = manager.get_copy(link_a.copy_id)
    time.sleep(1.2)  # let the link expire

    # Start a reaping pass that gets stuck inside rmtree for copy A.
    started = threading.Event()
    proceed = threading.Event()
    _block_rmtree_for(monkeypatch, copy_a.session_dir, started, proceed)
    reaper = threading.Thread(target=manager.reap_once, daemon=True)
    reaper.start()
    assert started.wait(15), "reaper did not enter the blocked rmtree"
    assert copy_a.status == "deleting"

    outcome: dict[str, object] = {}

    def waiter():
        try:
            outcome["link"] = manager.start_retrieval("vid-a", 30)
        except BaseException as exc:  # noqa: BLE001 - asserted below
            outcome["error"] = exc

    t = threading.Thread(target=waiter, daemon=True)
    t.start()
    # The new request cannot share a deleting copy and cannot reserve 4 MiB
    # (only 1 MiB free), so it waits for the deletion instead of failing.
    time.sleep(0.5)
    assert t.is_alive()
    assert "link" not in outcome and "error" not in outcome
    assert manager.capacity.reserved_bytes() == 4 * MiB

    # Other videos are served normally while this request waits.
    link_b = manager.start_retrieval("vid-b", 30)
    assert link_b.status == "ready"
    assert manager.capacity.reserved_bytes() == 5 * MiB

    # Let the deletion finish: the waiter gets its fresh copy.
    proceed.set()
    reaper.join(15)
    t.join(15)
    assert not t.is_alive()
    assert "error" not in outcome, outcome.get("error")
    link_a2 = outcome["link"]
    assert link_a2.status == "ready"
    assert link_a2.copy_id != copy_a.id
    assert copy_a.status == "deleted"
    # Copy B (4 MiB) + vid-b (1 MiB) are reserved; the old copy is gone.
    assert manager.capacity.reserved_bytes() == 5 * MiB
    assert not copy_a.session_dir.exists()
    # The new copy serves the right bytes.
    d = stack.client.get(f"/api/retrievals/{link_a2.id}/download")
    assert d.status_code == 200
    assert d.content == (stack.cold / "videos" / "a.mp4").read_bytes()


def test_new_request_fetches_second_copy_during_deletion_with_headroom(build_stack, monkeypatch):
    """With enough spare capacity the new request does NOT wait for the old
    copy's deletion: it immediately fetches another copy of the same video."""
    specs = [make_spec("vid-a", "videos/a.mp4", 4 * MiB, 11)]
    stack = build_stack(specs=specs, capacity_bytes=10 * MiB,
                        env_overrides={"REAP_INTERVAL_SECONDS": "3600"})
    manager = stack.manager

    link_a = manager.start_retrieval("vid-a", 1)
    copy_a = manager.get_copy(link_a.copy_id)
    time.sleep(1.2)

    started = threading.Event()
    proceed = threading.Event()
    _block_rmtree_for(monkeypatch, copy_a.session_dir, started, proceed)
    reaper = threading.Thread(target=manager.reap_once, daemon=True)
    reaper.start()
    assert started.wait(15)
    assert copy_a.status == "deleting"

    # 10 - 4 = 6 MiB free >= 4 MiB: a second copy is fetched at once.
    link_a2 = manager.start_retrieval("vid-a", 30)
    assert link_a2.status == "ready"
    assert link_a2.copy_id != copy_a.id
    assert manager.capacity.reserved_bytes() == 8 * MiB  # deleting old + new copy
    assert copy_a.status == "deleting"  # old copy still being deleted

    proceed.set()
    reaper.join(15)
    assert copy_a.status == "deleted"
    assert manager.capacity.reserved_bytes() == 4 * MiB

    d = stack.client.get(f"/api/retrievals/{link_a2.id}/download")
    assert d.status_code == 200
    assert d.content == (stack.cold / "videos" / "a.mp4").read_bytes()
