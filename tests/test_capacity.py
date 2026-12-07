"""Validation failures and shared byte-capacity enforcement."""

from __future__ import annotations

import threading

import pytest

from app.capacity import CapacityLedger
from app.errors import InsufficientCapacity
from app.manifest import ColdManifest
from app.sessions import SessionManager
from conftest import MiB, build_cold_tree, make_settings, make_spec


def _all_files(root):
    return [p for p in root.rglob("*") if p.is_file()]


def test_checksum_failure_rejects_and_leaves_no_temp(build_stack):
    specs = [make_spec("vid-bad", "videos/bad.mp4", 1 * MiB, 44)]
    stack = build_stack(specs=specs, capacity_bytes=16 * MiB, corrupt_digests={"vid-bad"})

    r = stack.client.post("/api/retrievals", json={"video_id": "vid-bad", "ttl_seconds": 30})
    assert r.status_code == 422
    body = r.json()
    assert body["error"] == "checksum_mismatch"
    assert body["details"]["expected"] == "0" * 64
    assert body["details"]["actual"] != "0" * 64

    # No temp/session files may remain in the hot directory.
    assert _all_files(stack.hot) == []

    # The failed request must not appear as a successful retrieval.
    listing = stack.client.get("/api/retrievals").json()
    assert all(x["video_id"] != "vid-bad" for x in listing["retrievals"])


def test_missing_cold_file_rejected(build_stack):
    specs = [make_spec("vid-gone", "videos/gone.mp4", 1 * MiB, 55)]
    stack = build_stack(specs=specs, capacity_bytes=16 * MiB)
    (stack.cold / "videos" / "gone.mp4").unlink()

    r = stack.client.post("/api/retrievals", json={"video_id": "vid-gone", "ttl_seconds": 30})
    assert r.status_code == 409
    assert r.json()["error"] == "cold_file_missing"
    assert _all_files(stack.hot) == []


def test_shared_capacity_rejects_but_other_retrievals_keep_working(build_stack):
    specs = [
        make_spec("vid-a", "videos/a.mp4", 2 * MiB, 11),
        make_spec("vid-b", "videos/b.mp4", 4 * MiB, 22),
        make_spec("vid-c", "videos/c.mp4", 2 * MiB, 33),
    ]
    stack = build_stack(specs=specs, capacity_bytes=6 * MiB)

    r1 = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 60})
    assert r1.status_code == 201, r1.text
    rid_a = r1.json()["retrieval_id"]
    copy_a = r1.json()["copy_id"]

    r2 = stack.client.post("/api/retrievals", json={"video_id": "vid-b", "ttl_seconds": 60})
    assert r2.status_code == 201, r2.text
    rid_b = r2.json()["retrieval_id"]
    copy_b = r2.json()["copy_id"]

    # 2 + 4 == 6 MiB fills the shared cap.  A second request for vid-a does NOT
    # need new quota: it shares the verified copy and gets its own link.
    r_shared = stack.client.post("/api/retrievals", json={"video_id": "vid-a", "ttl_seconds": 60})
    assert r_shared.status_code == 201, r_shared.text
    assert r_shared.json()["copy_id"] == copy_a
    assert r_shared.json()["retrieval_id"] != rid_a
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 6 * MiB

    # A 2 MiB retrieval of a video with no usable copy is rejected.
    r3 = stack.client.post("/api/retrievals", json={"video_id": "vid-c", "ttl_seconds": 60})
    assert r3.status_code == 507
    body = r3.json()
    assert body["error"] == "insufficient_capacity"
    details = body["details"]
    assert details["capacity_bytes"] == 6 * MiB
    assert details["reserved_bytes"] == 6 * MiB
    assert details["requested_bytes"] == 2 * MiB
    assert details["available_bytes"] == 0

    # Exactly two copy directories exist (the shared vid-a link added none),
    # each with its final file; no temps.
    copy_dirs = [p for p in stack.hot.iterdir() if p.is_dir()]
    assert sorted(p.name for p in copy_dirs) == sorted([copy_a, copy_b])
    assert list(stack.hot.rglob("*.part")) == []
    for cid in (copy_a, copy_b):
        files = list((stack.hot / cid).iterdir())
        assert len(files) == 1 and not files[0].name.startswith(".")

    # The rejected request must not affect existing retrievals: B still downloads.
    d = stack.client.get(f"/api/retrievals/{rid_b}/download")
    assert d.status_code == 200
    expected = (stack.cold / "videos" / "b.mp4").read_bytes()
    assert d.content == expected

    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 6 * MiB

    # Release every link -> both copies reclaimed, space returns, a new
    # retrieval fits again.
    assert stack.client.delete(f"/api/retrievals/{rid_a}").status_code == 200
    assert stack.client.delete(f"/api/retrievals/{r_shared.json()['retrieval_id']}").status_code == 200
    assert stack.client.delete(f"/api/retrievals/{rid_b}").status_code == 200
    assert stack.client.get("/healthz").json()["capacity"]["reserved_bytes"] == 0
    assert list(stack.hot.iterdir()) == []

    r4 = stack.client.post("/api/retrievals", json={"video_id": "vid-c", "ttl_seconds": 60})
    assert r4.status_code == 201, r4.text


def test_capacity_ledger_atomic_reserve():
    ledger = CapacityLedger(100)
    ledger.reserve("a", 60)
    with pytest.raises(InsufficientCapacity):
        ledger.reserve("b", 50)  # 60 + 50 > 100
    assert ledger.reserved_bytes() == 60
    assert ledger.release("a") == 60
    ledger.reserve("b", 50)  # now fits
    assert ledger.reserved_bytes() == 50


def test_inflight_temp_file_counts_against_capacity(tmp_path, monkeypatch):
    """While the temp file is being copied its full reservation is held."""
    from app import sessions as sessions_mod

    specs = [
        make_spec("vid-a", "videos/a.mp4", 4 * MiB, 11),
        make_spec("vid-b", "videos/b.mp4", 2 * MiB, 22),
    ]
    cold = tmp_path / "cold"
    build_cold_tree(cold, specs)
    settings = make_settings(tmp_path, capacity_bytes=5 * MiB)
    manifest = ColdManifest.load(settings.manifest_path)
    manager = SessionManager(settings, manifest)
    manager.reconcile_hot_dir()

    started = threading.Event()
    proceed = threading.Event()
    original_copy = sessions_mod.copy_verified

    def slow_copy(src, dst_tmp, expected_size, expected_sha, chunk_size=None, progress=None):
        dst_tmp.parent.mkdir(parents=True, exist_ok=True)
        dst_tmp.write_bytes(b"t" * 4096)  # temp file physically growing
        started.set()
        assert proceed.wait(15), "slow copy was never released"
        return original_copy(
            src, dst_tmp, expected_size, expected_sha,
            chunk_size=chunk_size, progress=progress,
        )

    monkeypatch.setattr(sessions_mod, "copy_verified", slow_copy)

    outcome: dict = {}

    def worker():
        try:
            outcome["session"] = manager.start_retrieval("vid-a", 30)
        except Exception as exc:  # pragma: no cover - asserted below
            outcome["error"] = exc

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    assert started.wait(15), "copy did not start"

    # Full size is reserved even though only 4 KiB has hit the temp file.
    assert manager.capacity.reserved_bytes() == 4 * MiB
    temp_files = list(settings.hot_dir.rglob("*.part"))
    assert len(temp_files) == 1
    assert temp_files[0].stat().st_size == 4096

    # A concurrent 2 MiB retrieval cannot fit in the remaining 1 MiB.
    with pytest.raises(InsufficientCapacity):
        manager.start_retrieval("vid-b", 30)

    proceed.set()
    thread.join(15)
    assert not thread.is_alive()
    session = outcome.get("session")
    assert session is not None and session.status == "ready"
    assert session.final_path.exists()
    assert not session.temp_path.exists()  # renamed atomically

    # Expired-less session is not reaped; force release reclaims everything.
    released = manager.release_now(session.id)
    assert released.status == "deleted"
    assert not session.session_dir.exists()
    assert manager.capacity.reserved_bytes() == 0
