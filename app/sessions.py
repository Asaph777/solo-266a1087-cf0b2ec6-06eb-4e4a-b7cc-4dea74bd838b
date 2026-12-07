"""Retrieval lifecycle: shared hot copies and per-request download links.

Model
-----
* A **HotCopy** is one physical copy of a recording on the hot disk.  It owns
  the capacity reservation (full size, reserved before the temp file exists)
  and goes ``copying -> ready -> deleting -> deleted`` (or ``failed``).
* A **RetrievalSession** is one download *link* issued to one requester.  Many
  links may point at the same HotCopy; each link has its own TTL that starts
  when the shared copy has been verified and published.

Sharing rules
-------------
* A request reuses a copy that is ``ready`` (verified, not yet deleting) or
  still ``copying`` — concurrent requests for the same recording share one
  cold->hot retrieval instead of starting duplicates.
* Every link is issued (and its TTL started) when the copy becomes ready;
  if the copy fails, every waiter receives the same error and may retry.
* A copy is deleted only after *all* its links expired (or were released)
  *and* every in-flight download on it has finished; the quota is returned
  only after the directory is confirmed gone.
* A new request that finds the old copy of its video already ``deleting``
  fetches a fresh copy when capacity allows, otherwise waits for the deletion
  to free the quota and retries — without blocking other videos.
"""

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
from .errors import (
    CopyNotFound,
    InsufficientCapacity,
    LinkExpired,
    RetrievalError,
    RetrievalNotFound,
    RetrievalNotReady,
)
from .manifest import ColdManifest, VideoEntry, verify_cold_entry
from .storage import atomic_replace, copy_verified, remove_path

logger = logging.getLogger("cold-retrieval.sessions")

STATUS_COPYING = "copying"
STATUS_READY = "ready"          # copy published / link issued; valid while now < expires_at
STATUS_DELETING = "deleting"    # copy reclaim in progress (CAS state)
STATUS_DELETED = "deleted"      # hot copy removed and quota released
STATUS_FAILED = "failed"        # copy/verification failed; temp cleaned

_TERMINAL_STATUSES = {STATUS_DELETED, STATUS_FAILED}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _iso_plus_seconds(seconds: int) -> str:
    return datetime.fromtimestamp(
        datetime.now(timezone.utc).timestamp() + seconds, tz=timezone.utc,
    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@dataclass
class HotCopy:
    """One physical hot-disk copy of a recording, shared by many links."""

    id: str
    video_id: str
    filename: str
    size_bytes: int
    sha256: str
    session_dir: Path
    temp_path: Path
    final_path: Path
    created_monotonic: float
    created_at: str
    status: str = STATUS_COPYING
    ready_at: str | None = None
    bytes_copied: int = 0
    active_downloads: int = 0   # in-flight streams across ALL links of this copy
    download_count: int = 0     # cumulative downloads across ALL links
    error: str | None = None
    error_exception: Exception | None = field(default=None, repr=False, compare=False)
    deleted_at: str | None = None
    released_bytes: int = 0
    links: list["RetrievalSession"] = field(
        default_factory=list, repr=False, compare=False,
    )
    # Signalled when the copy leaves "copying" (ready OR failed).
    ready_event: threading.Event = field(
        default_factory=threading.Event, repr=False, compare=False,
    )
    # Signalled only after the directory is gone AND the quota is released.
    deleted_event: threading.Event = field(
        default_factory=threading.Event, repr=False, compare=False,
    )

    def snapshot(self) -> dict[str, Any]:
        now = time.monotonic()
        live_links = sum(
            1 for link in self.links
            if link._status == STATUS_READY and not link.expired_by_clock(now)
        )
        return {
            "copy_id": self.id,
            "video_id": self.video_id,
            "filename": self.filename,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "status": self.status,
            "created_at": self.created_at,
            "ready_at": self.ready_at,
            "deleted_at": self.deleted_at,
            "bytes_copied": self.bytes_copied,
            "copy_progress": (
                round(self.bytes_copied / self.size_bytes, 4) if self.size_bytes else 1.0
            ),
            "active_downloads": self.active_downloads,
            "download_count": self.download_count,
            "link_count": len(self.links),
            "live_link_count": live_links,
            "links": [link.id for link in self.links],
            "released_bytes": self.released_bytes,
            "error": self.error,
        }


@dataclass
class RetrievalSession:
    """One download link issued to one requester, bound to a shared HotCopy."""

    id: str
    copy: HotCopy = field(repr=False, compare=False)
    ttl_seconds: int
    created_monotonic: float
    created_at: str
    _status: str = STATUS_COPYING   # copying (waiting for the copy) | ready | failed
    issued_at: str | None = None
    expires_at: str | None = None
    expires_monotonic: float = 0.0
    active_downloads: int = 0       # in-flight streams admitted via THIS link
    download_count: int = 0
    error: str | None = None

    # -- copy attributes exposed for convenience (the file is shared) --------
    @property
    def video_id(self) -> str:
        return self.copy.video_id

    @property
    def filename(self) -> str:
        return self.copy.filename

    @property
    def size_bytes(self) -> int:
        return self.copy.size_bytes

    @property
    def sha256(self) -> str:
        return self.copy.sha256

    @property
    def session_dir(self) -> Path:
        return self.copy.session_dir

    @property
    def temp_path(self) -> Path:
        return self.copy.temp_path

    @property
    def final_path(self) -> Path:
        return self.copy.final_path

    @property
    def copy_id(self) -> str:
        return self.copy.id

    @property
    def status(self) -> str:
        """Effective link status, reflecting the copy's terminal lifecycle."""
        if self._status != STATUS_READY:
            return self._status
        if self.copy.status == STATUS_DELETING:
            return STATUS_DELETING
        if self.copy.status == STATUS_DELETED:
            return STATUS_DELETED
        return STATUS_READY

    def expired_by_clock(self, now_monotonic: float | None = None) -> bool:
        if self._status != STATUS_READY or self.expires_at is None:
            return False
        now = time.monotonic() if now_monotonic is None else now_monotonic
        return now >= self.expires_monotonic

    def is_expired(self, now_monotonic: float | None = None) -> bool:
        return self.expired_by_clock(now_monotonic)

    def expires_in_seconds(self) -> float | None:
        if self._status != STATUS_READY or self.expires_at is None:
            return None
        return max(0.0, self.expires_monotonic - time.monotonic())

    def snapshot(self) -> dict[str, Any]:
        expires_in = self.expires_in_seconds()
        # "expired" means the TTL instant has been reached (or the link was
        # force-released), independent of whether the copy has since been
        # reclaimed; links still waiting for the copy never have an expiry set.
        expired = self.expires_at is not None and time.monotonic() >= self.expires_monotonic
        return {
            "retrieval_id": self.id,
            "copy_id": self.copy.id,
            "video_id": self.copy.video_id,
            "filename": self.copy.filename,
            "size_bytes": self.copy.size_bytes,
            "sha256": self.copy.sha256,
            "ttl_seconds": self.ttl_seconds,
            "status": self.status,
            "copy_status": self.copy.status,
            "links_on_copy": len(self.copy.links),
            "issued_at": self.issued_at,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "expires_in_seconds": (round(expires_in, 3) if expires_in is not None else None),
            "expired": expired,
            "active_downloads": self.active_downloads,
            "download_count": self.download_count,
            "copy_active_downloads": self.copy.active_downloads,
            "copy_download_count": self.copy.download_count,
            "bytes_copied": self.copy.bytes_copied,
            "copy_progress": (
                round(self.copy.bytes_copied / self.copy.size_bytes, 4)
                if self.copy.size_bytes else 1.0
            ),
            "error": self.error,
            "deleted_at": self.copy.deleted_at,
            "released_bytes": self.copy.released_bytes,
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
    """Owns the link registry, the copy registry, the byte ledger and all
    lifecycle transitions."""

    def __init__(self, settings: Settings, manifest: ColdManifest):
        self.settings = settings
        self.manifest = manifest
        self.capacity = CapacityLedger(settings.capacity_bytes)
        self._sessions: dict[str, RetrievalSession] = {}   # link id -> link
        self._copies: dict[str, HotCopy] = {}              # copy id -> copy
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

        # Fast path: a verified copy (ready) or an in-flight retrieval
        # (copying) for the same recording is shared — no cold IO, no extra
        # quota.  The new link is issued now if the copy is already ready.
        with self._lock:
            copy = self._find_shareable_copy_locked(video_id)
            if copy is not None:
                link = self._attach_link_locked(copy, ttl_seconds)
        if copy is not None:
            logger.info(
                "retrieval %s shares %s copy %s of video=%s (copy status=%s)",
                link.id, "in-flight" if link._status == STATUS_COPYING else "verified",
                copy.id, video_id, copy.status,
            )
            return self._await_link(copy, link)

        # Slow path: a new copy is needed.  Complete cold-side validation
        # BEFORE reserving capacity or registering anything: existence, exact
        # size and full SHA-256 of the cold recording.  A validation failure
        # therefore leaves no copy/link records and no files behind.
        verify_cold_entry(entry, s.cold_dir, s.copy_chunk_size)

        producer = False
        while True:
            with self._lock:
                # Another request may have started/finished a shared copy
                # while we were verifying the cold bytes.
                copy = self._find_shareable_copy_locked(video_id)
                if copy is not None:
                    link = self._attach_link_locked(copy, ttl_seconds)
                    break
                deleting = self._find_deleting_copy_locked(video_id)
                copy_id = uuid.uuid4().hex
                # Reserve the full size against the shared cap BEFORE the temp
                # file is created.  The reservation covers the temp file while
                # it grows and the final copy; it is released only after the
                # copy's deletion is confirmed.
                try:
                    self.capacity.reserve(copy_id, entry.size_bytes)
                except InsufficientCapacity:
                    if deleting is None:
                        raise
                    # The old copy of this very recording is being deleted and
                    # will free exactly what we need: wait for it instead of
                    # failing.  The wait happens outside the lock, so other
                    # videos keep being served meanwhile.
                    wait_on = deleting.deleted_event
                else:
                    copy = self._build_copy(copy_id, entry)
                    self._copies[copy_id] = copy
                    link = self._attach_link_locked(copy, ttl_seconds)
                    producer = True
                    break
            logger.info(
                "retrieval for video=%s waits for old copy %s to finish deleting",
                video_id, deleting.id,
            )
            wait_on.wait()

        if producer:
            self._produce(copy, entry)
        return self._await_link(copy, link)

    def _build_copy(self, copy_id: str, entry: VideoEntry) -> HotCopy:
        s = self.settings
        safe_filename = Path(entry.filename).name or f"{entry.video_id}.mp4"
        session_dir = s.hot_dir / copy_id
        return HotCopy(
            id=copy_id,
            video_id=entry.video_id,
            filename=safe_filename,
            size_bytes=entry.size_bytes,
            sha256=entry.sha256,
            session_dir=session_dir,
            temp_path=session_dir / f".{safe_filename}.part",
            final_path=session_dir / safe_filename,
            created_monotonic=time.monotonic(),
            created_at=utc_now_iso(),
        )

    def _find_shareable_copy_locked(self, video_id: str) -> HotCopy | None:
        """A copy that may serve new links: verified-and-ready, or still being
        retrieved (its waiters share the outcome).  Copies that started
        deleting, are deleted or failed are never shared."""
        for copy in self._copies.values():
            if copy.video_id == video_id and copy.status in (STATUS_COPYING, STATUS_READY):
                return copy
        return None

    def _find_deleting_copy_locked(self, video_id: str) -> HotCopy | None:
        for copy in self._copies.values():
            if copy.video_id == video_id and copy.status == STATUS_DELETING:
                return copy
        return None

    def _attach_link_locked(self, copy: HotCopy, ttl_seconds: int) -> RetrievalSession:
        """Create a link on ``copy``.  Must be called under the manager lock so
        the reaper can never delete a copy that just gained a live link."""
        link = RetrievalSession(
            id=uuid.uuid4().hex,
            copy=copy,
            ttl_seconds=ttl_seconds,
            created_monotonic=time.monotonic(),
            created_at=utc_now_iso(),
        )
        copy.links.append(link)
        self._sessions[link.id] = link
        if copy.status == STATUS_READY:
            self._issue_link_locked(link)
        return link

    def _issue_link_locked(self, link: RetrievalSession) -> None:
        """Issue a waiting link and start its TTL clock (manager lock held)."""
        link._status = STATUS_READY
        link.issued_at = utc_now_iso()
        link.expires_at = _iso_plus_seconds(link.ttl_seconds)
        link.expires_monotonic = time.monotonic() + link.ttl_seconds

    def _await_link(self, copy: HotCopy, link: RetrievalSession) -> RetrievalSession:
        """Block until the shared copy resolves; return the ready link or
        raise the copy's error (every waiter gets the same failure)."""
        if link._status == STATUS_COPYING:
            copy.ready_event.wait()
        if link._status == STATUS_FAILED:
            exc = copy.error_exception
            if isinstance(exc, RetrievalError):
                # Fresh instance for this waiter (same code/status/details).
                raise type(exc)(exc.message, details=dict(exc.details))
            if exc is not None:
                raise exc
            raise RetrievalError(link.error or "shared copy failed")
        return link

    def _produce(self, copy: HotCopy, entry: VideoEntry) -> None:
        """Copy cold->hot with a second streaming digest check and publish.

        Runs in the requesting thread of whichever request created the copy;
        concurrent requests for the same recording wait on ``ready_event``.
        """
        s = self.settings
        try:
            copy.session_dir.mkdir(parents=True, exist_ok=True)

            def _progress(copied: int, total: int) -> None:
                copy.bytes_copied = copied

            copy_verified(
                entry.resolve_path(s.cold_dir),
                copy.temp_path,
                entry.size_bytes,
                entry.sha256,
                chunk_size=s.copy_chunk_size,
                progress=_progress,
            )
            # Atomic publish; waiting links are issued at this instant and
            # each TTL countdown starts now ("从这时开始计时").
            atomic_replace(copy.temp_path, copy.final_path)
        except Exception as exc:
            self._fail_copy(copy, exc)
            raise
        self._mark_ready(copy)

    def _mark_ready(self, copy: HotCopy) -> None:
        with self._lock:
            copy.status = STATUS_READY
            copy.ready_at = utc_now_iso()
            copy.bytes_copied = copy.size_bytes
            for link in copy.links:
                if link._status == STATUS_COPYING:
                    self._issue_link_locked(link)
        copy.ready_event.set()
        logger.info(
            "copy %s ready: video=%s bytes=%d links=%d",
            copy.id, copy.video_id, copy.size_bytes, len(copy.links),
        )

    def _fail_copy(self, copy: HotCopy, exc: Exception) -> None:
        """Fail the copy and every link still waiting on it.

        Only this copy's directory and reservation are cleaned up; other
        copies and the cold store are untouched.  A later request simply
        starts a fresh copy (retry).
        """
        logger.warning("copy %s failed for video=%s: %s", copy.id, copy.video_id, exc)
        remove_path(copy.session_dir)
        released = self.capacity.release(copy.id)
        with self._lock:
            copy.status = STATUS_FAILED
            copy.error = f"{type(exc).__name__}: {exc}"
            copy.error_exception = exc
            copy.released_bytes = released
            for link in copy.links:
                if link._status == STATUS_COPYING:
                    link._status = STATUS_FAILED
                    link.error = copy.error
        copy.ready_event.set()

    # -------------------------------------------------------------- downloads
    def admit_download(self, rid: str) -> RetrievalSession:
        """Admit a new download attempt on a link.

        Called at the very start of a GET download.  Admission is atomic with
        expiry checking and active-count increment under the manager lock, so
        the reaper cannot delete a copy that has just been admitted.  Expired
        or released links are rejected here; streams admitted before expiry
        are never cut.
        """
        with self._lock:
            session = self._sessions.get(rid)
            if session is None:
                raise RetrievalNotFound(f"retrieval {rid} not found", details={"retrieval_id": rid})
            copy = session.copy
            if session._status == STATUS_FAILED:
                raise RetrievalNotReady(
                    f"retrieval {rid} failed: {session.error}",
                    details={"retrieval_id": rid, "error": session.error},
                )
            if session._status == STATUS_COPYING:
                raise RetrievalNotReady(
                    f"retrieval {rid} is still waiting for its hot copy",
                    details={"retrieval_id": rid, "status": STATUS_COPYING},
                )
            if copy.status in (STATUS_DELETING, STATUS_DELETED):
                # The link existed but its TTL elapsed (or it was released) and
                # the hot copy is gone or going: this is still an expired link,
                # not an unknown resource -> 410 per the expiry contract.
                raise LinkExpired(
                    f"retrieval {rid} link expired and its hot copy was reclaimed"
                    f" at {copy.deleted_at}",
                    details={
                        "retrieval_id": rid,
                        "copy_id": copy.id,
                        "expires_at": session.expires_at,
                        "deleted_at": copy.deleted_at,
                        "status": copy.status,
                    },
                )
            if session.expired_by_clock():
                raise LinkExpired(
                    f"retrieval {rid} link expired at {session.expires_at}",
                    details={
                        "retrieval_id": rid,
                        "copy_id": copy.id,
                        "expires_at": session.expires_at,
                        "active_downloads": session.active_downloads,
                    },
                )
            session.active_downloads += 1
            session.download_count += 1
            copy.active_downloads += 1
            copy.download_count += 1
            return session

    def download_finished(self, rid: str) -> None:
        """Record stream end (success, error or client disconnect) and reap."""
        with self._lock:
            session = self._sessions.get(rid)
            if session is not None and session.active_downloads > 0:
                session.active_downloads -= 1
                copy = session.copy
                if copy.active_downloads > 0:
                    copy.active_downloads -= 1
        # The last finisher may make a fully-expired copy reclaimable now.
        self.reap_once()

    # ----------------------------------------------------------------- reaping
    def reap_once(self) -> ReapReport:
        report = ReapReport()
        candidates: list[HotCopy] = []
        with self._lock:
            now_mono = time.monotonic()
            for copy in self._copies.values():
                if copy.status != STATUS_READY:
                    continue
                if any(
                    link._status == STATUS_READY and not link.expired_by_clock(now_mono)
                    for link in copy.links
                ):
                    # At least one live link keeps the copy available.
                    report.not_expired += 1
                    continue
                if copy.active_downloads > 0:
                    # All links expired but downloads still run: keep the copy.
                    report.still_active.append(
                        {"copy_id": copy.id, "video_id": copy.video_id,
                         "active_downloads": copy.active_downloads}
                    )
                    continue
                # CAS to DELETING so concurrent reapers/finishers delete once.
                copy.status = STATUS_DELETING
                candidates.append(copy)

        for copy in candidates:
            try:
                # active_downloads == 0 guarantees every stream closed its fd.
                import shutil

                shutil.rmtree(copy.session_dir)
                if copy.session_dir.exists():
                    raise OSError(f"copy directory still exists after removal: {copy.session_dir}")
                # Quota is returned only after the deletion is confirmed...
                released = self.capacity.release(copy.id)
                with self._lock:
                    copy.status = STATUS_DELETED
                    copy.deleted_at = utc_now_iso()
                    copy.released_bytes = released
                # ...and only then may requests waiting for this deletion
                # retry their reservation.
                copy.deleted_event.set()
                report.deleted.append(
                    {
                        "copy_id": copy.id,
                        "video_id": copy.video_id,
                        "size_bytes": copy.size_bytes,
                        "released_bytes": released,
                        "deleted_at": copy.deleted_at,
                    }
                )
                logger.info(
                    "reclaimed copy %s of video=%s (%d bytes released to hot pool)",
                    copy.id, copy.video_id, released,
                )
            except Exception as exc:  # deletion failure: retry next round
                logger.exception("failed to reclaim copy %s", copy.id)
                with self._lock:
                    if copy.status == STATUS_DELETING:
                        copy.status = STATUS_READY
                report.still_active.append(
                    {"copy_id": copy.id, "video_id": copy.video_id,
                     "active_downloads": copy.active_downloads,
                     "delete_error": str(exc)}
                )
        return report

    def release_now(self, rid: str) -> RetrievalSession:
        """Force one link to expire now (manual release / cleanup API).

        Other links on the same copy keep it available; the copy is deleted
        once every link expired and all downloads finished, exactly like
        natural expiry.
        """
        with self._lock:
            session = self._sessions.get(rid)
            if session is None:
                raise RetrievalNotFound(f"retrieval {rid} not found", details={"retrieval_id": rid})
            if session._status == STATUS_FAILED:
                raise RetrievalNotReady(
                    f"retrieval {rid} failed: {session.error}",
                    details={"retrieval_id": rid, "error": session.error},
                )
            if session.copy.status == STATUS_DELETED:
                return session
            now_mono = time.monotonic()
            if session._status == STATUS_READY:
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

    def get_copy(self, copy_id: str) -> HotCopy:
        with self._lock:
            copy = self._copies.get(copy_id)
        if copy is None:
            raise CopyNotFound(
                f"hot copy {copy_id} not found",
                details={"copy_id": copy_id},
            )
        return copy

    def list_copies(self) -> list[HotCopy]:
        with self._lock:
            return sorted(self._copies.values(), key=lambda c: c.created_monotonic, reverse=True)


def reaper_loop(manager: SessionManager, interval_seconds: float, stop_event: threading.Event) -> None:
    """Background daemon loop that periodically reaps expired retrievals."""
    logger.info("reaper thread started (interval=%.3fs)", interval_seconds)
    while not stop_event.wait(interval_seconds):
        try:
            manager.reap_once()
        except Exception:  # never let the loop die
            logger.exception("reaper iteration failed")
    logger.info("reaper thread stopped")
