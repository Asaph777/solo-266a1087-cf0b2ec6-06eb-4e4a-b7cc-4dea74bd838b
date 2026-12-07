"""Shared hot-disk byte quota ledger.

Every retrieval reserves the full size of its recording *before* its temp file
is created.  The reservation stays held while the temp file is being copied and
while the final hot copy is served, and is released only when the hot copy is
deleted.  Therefore in-flight temp files are automatically counted against the
shared concurrent cap — the ledger never relies on scanning the directory.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from .errors import InsufficientCapacity


@dataclass(frozen=True)
class CapacitySnapshot:
    limit_bytes: int
    reserved_bytes: int
    available_bytes: int
    reservations: dict[str, int]

    def to_dict(self) -> dict:
        return {
            "limit_bytes": self.limit_bytes,
            "reserved_bytes": self.reserved_bytes,
            "available_bytes": self.available_bytes,
            "reservation_count": len(self.reservations),
            "reservations": dict(sorted(self.reservations.items())),
        }


class CapacityLedger:
    def __init__(self, limit_bytes: int):
        if limit_bytes <= 0:
            raise ValueError("capacity limit must be positive")
        self.limit_bytes = int(limit_bytes)
        self._lock = threading.Lock()
        self._reserved: dict[str, int] = {}

    def reserve(self, key: str, size_bytes: int) -> None:
        """Atomically reserve ``size_bytes`` for ``key``.

        Raises :class:`InsufficientCapacity` (HTTP 507) when the shared cap
        would be exceeded.  The check-and-insert is atomic under the lock so
        concurrent retrievals cannot both pass the check.
        """
        if size_bytes <= 0:
            raise ValueError("reservation size must be positive")
        with self._lock:
            used = sum(self._reserved.values())
            if used + size_bytes > self.limit_bytes:
                raise InsufficientCapacity(
                    "hot disk capacity exhausted for concurrent retrievals",
                    details={
                        "capacity_bytes": self.limit_bytes,
                        "reserved_bytes": used,
                        "requested_bytes": size_bytes,
                        "available_bytes": max(0, self.limit_bytes - used),
                        "retrieval_id": key,
                    },
                )
            self._reserved[key] = size_bytes

    def release(self, key: str) -> int:
        """Release a reservation; returns the released byte count (0 if absent)."""
        with self._lock:
            return self._reserved.pop(key, 0)

    def reserved_bytes(self) -> int:
        with self._lock:
            return sum(self._reserved.values())

    def snapshot(self) -> CapacitySnapshot:
        with self._lock:
            reserved = dict(self._reserved)
        used = sum(reserved.values())
        return CapacitySnapshot(
            limit_bytes=self.limit_bytes,
            reserved_bytes=used,
            available_bytes=max(0, self.limit_bytes - used),
            reservations=reserved,
        )
