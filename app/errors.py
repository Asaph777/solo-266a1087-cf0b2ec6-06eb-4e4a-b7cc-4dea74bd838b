"""Domain errors carrying a stable API error code and HTTP status."""

from __future__ import annotations


class RetrievalError(Exception):
    """Base class for all expected, client-visible retrieval failures."""

    code: str = "retrieval_error"
    status_code: int = 400

    def __init__(self, message: str | None = None, *, details: dict | None = None):
        super().__init__(message or self.code)
        self.message = message or self.code
        self.details = details or {}

    def to_dict(self) -> dict:
        payload = {"error": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload


class VideoNotFound(RetrievalError):
    code = "video_not_found"
    status_code = 404


class ManifestError(RetrievalError):
    code = "manifest_invalid"
    status_code = 500


class ColdFileMissing(RetrievalError):
    code = "cold_file_missing"
    status_code = 409


class ChecksumMismatch(RetrievalError):
    code = "checksum_mismatch"
    status_code = 422


class InvalidTtl(RetrievalError):
    code = "invalid_ttl"
    status_code = 422


class InsufficientCapacity(RetrievalError):
    code = "insufficient_capacity"
    status_code = 507


class RetrievalNotFound(RetrievalError):
    code = "retrieval_not_found"
    status_code = 404


class CopyNotFound(RetrievalError):
    code = "copy_not_found"
    status_code = 404


class LinkExpired(RetrievalError):
    code = "link_expired"
    status_code = 410


class RetrievalNotReady(RetrievalError):
    code = "retrieval_not_ready"
    status_code = 409


class HotCopyUnreadable(RetrievalError):
    code = "hot_copy_unreadable"
    status_code = 500
