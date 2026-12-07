"""Retrieval session lifecycle: copy, issue, serve, expire, reclaim."""

from __future__ import annotations

import logging
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .capacity import CapacityLedger
from .config import Settings
from .errors import LinkExpired, RetrievalNotFound, RetrievalNotReady
from .manifest import ColdManifest, VideoEntry, verify_cold_entry
from .storage import atomic_replace, copy_verified, remove_path

logger = logging.getLogger("cold-retrieval.sessions")

STATUS_COPYING = "copying"
STATUS_READY = "ready"          # link issued; valid while now < expires_at
STATUS_DELETING = "deleting"    # reclaim in progress (CAS state)
STATUS_DELETED = "deleted"      # hot copy removed and quota released
STATUS_FAILED = "failed"        # copy/verification failed; temp cleaned

_TERMINAL_STATUSES = {STATUS_DELETED, STATUS_FAILED}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class RetrievalSession:
    id: str
    video_id: str
    filename: str
    size_bytes: int
    sha256: str
    ttl_seconds: int
    hot_dir: Path
    session_dir: Path
    temp_path: Path
    final_path: Path
    created_monotonic: float
    created_at: str
    status: str = STATUS_COPYING
    issued_at: str | None = None
    expires_at: str | None = None
    expires_monotonic: float = 0.0
    active_downloads: int = 0
    download_count: int = 0
    bytes_copied: int = 0
    error: str | None = None
    deleted_at: str | None = None
    released_bytes: int = 0

    def is_expired(self, now_monotonic: float | None = None) -> bool:
        if self.status != STATUS_READY or self.expires_at is None:
            return False
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return now >= self.expires_monotonic

    def expires_in_seconds(self) -> float | None:
        if self.status != STATUS_READY or self.expires_at is None:
            return None
        return max(0.0, self.expires_monotonic - time.monotonic())

    def snapshot(self) -> dict[str, Any]:
        expires_in = self.expires_in_seconds()
        # "expired" means the TTL instant has been reached (or the link was
        # force-released), independent of whether the copy has since been
        # reclaimed; COPYING/FAILED sessions never have an expiry set.
        expired = self.expires_at is not None and time.monotonic() >= self.expires_monotonic
        return {
            "retrieval_id": self.id,
            "video_id": self.video_id,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "ttl_seconds": self.ttl_seconds,
            "status": self.status,
            "issued_at": self.issued_at,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "expires_in_seconds": (round(expires_in, 3) if expires_in is not None else None),
            "expired": expired,
            "active_downloads": self.active_downloads,
            "download_count": self.download_count,
            "bytes_copied": self.bytes_copied,
            "copy_progress": (
                round(self.bytes_copied / self.size_bytes, 4) if self.size_bytes else 1.0
            ),
            "error": self.error,
            "deleted_at": self.deleted_at,
            "released_bytes": self.released_bytes,
            "download_url": f"/api/retrievals/{self.id}/download",
        }


@dataclass
class ReapReport:
    deleted: list[dict[str, Any]] = field(default_factory=list)
    still_active: list[dict[str, Any]] = field(default_factory=list)
    not_expired: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "deleted_count": len(self.deleted),
            "active_waited_count": len(self.still_active),
            "deleted": self.deleted,
            "still_active": self.still_active,
        }


class SessionManager:
    """Owns the registry, the byte ledger and all lifecycle transitions."""

    def __init__(self, settings: Settings, manifest: ColdManifest):
        self.settings = settings
        self.manifest = manifest
        self.capacity = CapacityLedger(settings.capacity_bytes)
        self._sessions: dict[str, RetrievalSession] = {}
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ setup
    def reconcile_hot_dir(self) -> None:
        """Remove orphaned hot cache from previous processes.

        Session state is in-memory, so after a restart nothing can still own
        files in HOT_DIR; wiping the cache keeps ledger accounting exact.
        """
        hot = self.settings.hot_dir
        hot.mkdir(parents=True, exist_ok=True)
        removed = 0
        for child in hot.iterdir():
            remove_path(child)
            removed += 1
        logger.info("hot directory reconciled at %s (removed %d orphan entries)", hot, removed)

    # ------------------------------------------------------------- retrieval
    def start_retrieval(self, video_id: str, ttl_seconds: int) -> RetrievalSession:
        s = self.settings
        if not isinstance(ttl_seconds, int) or isinstance(ttl_seconds, bool):
            from .errors import InvalidTtl

            raise InvalidTtl("ttl_seconds must be an integer")
        if ttl_seconds < s.ttl_min_seconds or ttl_seconds > s.ttl_max_seconds:
            from .errors import InvalidTtl

            raise InvalidTtl(
                f"ttl_seconds must be between {s.ttl_min_seconds} and {s.ttl_max_seconds}",
                details={
                    "ttl_seconds": ttl_seconds,
                    "min": s.ttl_min_seconds,
                    "max": s.ttl_max_seconds,
                },
            )

        entry: VideoEntry = self.manifest.require(video_id)

        # 1) Complete cold-side validation BEFORE touching hot capacity:
        #    existence, exact size and full SHA-256 of the cold recording.
        verify_cold_entry(entry, s.cold_dir, s.copy_chunk_size)

        # 2) Reserve the full size against the shared cap.  This reservation
        #    covers the temp file growing during copy as well as the final
        #    hot copy; it is released only at deletion.
        rid = uuid.uuid4().hex
        self.capacity.reserve(rid, entry.size_bytes)  # raises InsufficientCapacity

        safe_filename = Path(entry.filename).name or f"{entry.video_id}.mp4"
        session_dir = s.hot_dir / rid
        temp_path = session_dir / f".{safe_filename}.part"
        final_path = session_dir / safe_filename

        session = RetrievalSession(
            id=rid,
            video_id=entry.video_id,
            filename=safe_filename,
            size_bytes=entry.size_bytes,
            sha256=entry.sha256,
            ttl_seconds=ttl_seconds,
            hot_dir=s.hot_dir,
            session_dir=session_dir,
            temp_path=temp_path,
            final_path=final_path,
            created_monotonic=time.monotonic(),
            created_at=utc_now_iso(),
        )
        with self._lock:
            self._sessions[rid] = session

        try:
            session_dir.mkdir(parents=True, exist_ok=True)

            def _progress(copied: int, total: int) -> None:
                session.bytes_copied = copied

            # 3) Copy to temp with a second full-stream digest check.
            copy_verified(
                entry.resolve_path(s.cold_dir),
                temp_path,
                entry.size_bytes,
                entry.sha256,
                chunk_size=s.copy_chunk_size,
                progress=_progress,
            )
            # 4) Atomic publish; the download link is born at this instant and
            #    the TTL countdown starts now ("从这时开始计时").
            atomic_replace(temp_path, final_path)
            now_mono = time.monotonic()
            with self._lock:
                session.status = STATUS_READY
                session.issued_at = utc_now_iso()
                session.expires_at = datetime.fromtimestamp(
                    datetime.now(timezone.utc).timestamp() + ttl_seconds,
                    tz=timezone.utc,
                ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
                session.expires_monotonic = now_mono + ttl_seconds
                session.bytes_copied = entry.size_bytes
            logger.info(
                "retrieval %s ready: video=%s bytes=%d ttl=%ds expires=%s",
                rid, video_id, entry.size_bytes, ttl_seconds, session.expires_at,
            )
            return session
        except Exception as exc:
            # Any failure (capacity is already reserved, copy/hash/IO error):
            # remove ONLY this request's temp/session directory and release
            # its quota.  Other retrievals and cold reads are untouched.
            logger.warning("retrieval %s failed for video=%s: %s", rid, video_id, exc)
            remove_path(session_dir)
            released = self.capacity.release(rid)
            with self._lock:
                session.status = STATUS_FAILED
                session.error = f"{type(exc).__name__}: {exc}"
                session.released_bytes = released
            raise

    # -------------------------------------------------------------- downloads
    def admit_download(self, rid: str) -> RetrievalSession:
        """Admit a new download attempt.

        Called at the very start of a GET download.  Admission is atomic with
        expiry checking and active-count increment under the manager lock, so
        the reaper cannot delete a copy that has just been admitted.  Expired
        links are rejected here; streams admitted before expiry are never cut.
        """
        with self._lock:
            session = self._sessions.get(rid)
            if session is None:
                raise RetrievalNotFound(f"retrieval {rid} not found", details={"retrieval_id": rid})
            if session.status == STATUS_DELETED:
                # The link existed but its TTL elapsed (or it was released) and
                # the hot copy was reclaimed: this is still an expired link,
                # not an unknown resource -> 410 per the expiry contract.
                raise LinkExpired(
                    f"retrieval {rid} link expired and its hot copy was reclaimed"
                    f" at {session.deleted_at}",
                    details={
                        "retrieval_id": rid,
                        "expires_at": session.expires_at,
                        "deleted_at": session.deleted_at,
                        "status": STATUS_DELETED,
                    },
                )
            if session.status == STATUS_FAILED:
                raise RetrievalNotReady(
                    f"retrieval {rid} failed: {session.error}",
                    details={"retrieval_id": rid, "error": session.error},
                )
            if session.status in (STATUS_COPYING, STATUS_DELETING):
                raise RetrievalNotReady(
                    f"retrieval {rid} is {session.status}",
                    details={"retrieval_id": rid, "status": session.status},
                )
            if session.is_expired():
                raise LinkExpired(
                    f"retrieval {rid} link expired at {session.expires_at}",
                    details={
                        "retrieval_id": rid,
                        "expires_at": session.expires_at,
                        "active_downloads": session.active_downloads,
                    },
                )
            session.active_downloads += 1
            session.download_count += 1
            return session

    def download_finished(self, rid: str) -> None:
        """Record stream end (success, error or client disconnect) and reap."""
        with self._lock:
            session = self._sessions.get(rid)
            if session is not None and session.active_downloads > 0:
                session.active_downloads -= 1
        # The last finisher may make an expired session reclaimable immediately.
        self.reap_once()

    # ----------------------------------------------------------------- reaping
    def reap_once(self) -> ReapReport:
        report = ReapReport()
        candidates: list[RetrievalSession] = []
        with self._lock:
            now_mono = time.monotonic()
            for session in self._sessions.values():
                if session.status != STATUS_READY:
                    continue
                if now_mono < session.expires_monotonic:
                    report.not_expired += 1
                    continue
                if session.active_downloads > 0:
                    # Expired but downloads still running: keep the hot copy.
                    report.still_active.append(
                        {"retrieval_id": session.id, "active_downloads": session.active_downloads}
                    )
                    continue
                # CAS to DELETING so concurrent reapers/finishers delete once.
                session.status = STATUS_DELETING
                candidates.append(session)

        for session in candidates:
            try:
                # active_downloads == 0 guarantees every stream closed its fd.
                import shutil

                shutil.rmtree(session.session_dir)
                if session.session_dir.exists():
                    raise OSError(f"session directory still exists after removal: {session.session_dir}")
                released = self.capacity.release(session.id)
                with self._lock:
                    session.status = STATUS_DELETED
                    session.deleted_at = utc_now_iso()
                    session.released_bytes = released
                report.deleted.append(
                    {
                        "retrieval_id": session.id,
                        "video_id": session.video_id,
                        "size_bytes": session.size_bytes,
                        "released_bytes": released,
                        "deleted_at": session.deleted_at,
                    }
                )
                logger.info(
                    "reclaimed retrieval %s (%d bytes released to hot pool)",
                    session.id, released,
                )
            except Exception as exc:  # deletion failure: retry next round
                logger.exception("failed to reclaim retrieval %s", session.id)
                with self._lock:
                    if session.status == STATUS_DELETING:
                        session.status = STATUS_READY
                report.still_active.append(
                    {"retrieval_id": session.id, "active_downloads": session.active_downloads,
                     "delete_error": str(exc)}
                )
        return report

    def release_now(self, rid: str) -> RetrievalSession:
        """Force a link to expire now (manual release / cleanup API).

        If downloads are active the copy is retained until they finish, exactly
        like natural expiry; the reaper (or the stream-finish hook) deletes it.
        """
        with self._lock:
            session = self._sessions.get(rid)
            if session is None:
                raise RetrievalNotFound(f"retrieval {rid} not found", details={"retrieval_id": rid})
            if session.status == STATUS_DELETED:
                return session
            if session.status == STATUS_FAILED:
                raise RetrievalNotReady(
                    f"retrieval {rid} failed: {session.error}",
                    details={"retrieval_id": rid, "error": session.error},
                )
            now_mono = time.monotonic()
            if session.status == STATUS_READY:
                session.expires_monotonic = min(session.expires_monotonic, now_mono)
                session.expires_at = utc_now_iso()
        self.reap_once()
        return self.get_session(rid)

    # ----------------------------------------------------------------- reads
    def get_session(self, rid: str) -> RetrievalSession:
        with self._lock:
            session = self._sessions.get(rid)
        if session is None:
            raise RetrievalNotFound(f"retrieval {rid} not found", details={"retrieval_id": rid})
        return session

    def list_sessions(self) -> list[RetrievalSession]:
        with self._lock:
            return sorted(self._sessions.values(), key=lambda s: s.created_monotonic, reverse=True)


def reaper_loop(manager: SessionManager, interval_seconds: float, stop_event: threading.Event) -> None:
    """Background daemon loop that periodically reaps expired retrievals."""
    logger.info("reaper thread started (interval=%.3fs)", interval_seconds)
    while not stop_event.wait(interval_seconds):
        try:
            manager.reap_once()
        except Exception:  # never let the loop die
            logger.exception("reaper iteration failed")
    logger.info("reaper thread stopped")
