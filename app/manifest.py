"""Cold-storage manifest model, loading and full byte verification."""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .errors import ChecksumMismatch, ColdFileMissing, ManifestError

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class VideoEntry:
    video_id: str
    path: str  # relative to the cold root, e.g. "videos/cam-....mp4"
    filename: str
    size_bytes: int
    sha256: str
    camera: str = ""
    location: str = ""
    recorded_at: str = ""
    duration_seconds: int = 0
    note: str = ""
    extra: dict[str, Any] = field(default_factory=dict)

    def resolve_path(self, cold_dir: Path) -> Path:
        """Resolve the entry path and refuse any escape from the cold root."""
        cold_root = cold_dir.resolve(strict=False)
        target = (cold_root / self.path).resolve(strict=False)
        if target == cold_root or not target.is_relative_to(cold_root):
            raise ManifestError(
                f"manifest entry {self.video_id!r} escapes cold directory: {self.path!r}",
                details={"video_id": self.video_id, "path": self.path},
            )
        return target

    def to_public(self) -> dict[str, Any]:
        return {
            "video_id": self.video_id,
            "filename": self.filename,
            "path": self.path,
            "size_bytes": self.size_bytes,
            "sha256": self.sha256,
            "camera": self.camera,
            "location": self.location,
            "recorded_at": self.recorded_at,
            "duration_seconds": self.duration_seconds,
            "note": self.note,
        }


@dataclass
class ColdManifest:
    schema_version: str
    generated_at: str
    videos: list[VideoEntry]
    raw: dict[str, Any]

    def __post_init__(self) -> None:
        self._by_id: dict[str, VideoEntry] = {v.video_id: v for v in self.videos}
        if len(self._by_id) != len(self.videos):
            raise ManifestError("manifest contains duplicate video_id entries")

    def get(self, video_id: str) -> VideoEntry | None:
        return self._by_id.get(video_id)

    def require(self, video_id: str) -> VideoEntry:
        entry = self.get(video_id)
        if entry is None:
            from .errors import VideoNotFound

            raise VideoNotFound(
                f"unknown video_id: {video_id!r}",
                details={"video_id": video_id, "known": sorted(self._by_id)},
            )
        return entry

    @classmethod
    def load(cls, manifest_path: Path) -> "ColdManifest":
        try:
            raw = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ManifestError(
                f"cold manifest not found: {manifest_path}",
                details={"manifest_path": str(manifest_path)},
            ) from exc
        except json.JSONDecodeError as exc:
            raise ManifestError(
                f"cold manifest is not valid JSON: {exc}",
                details={"manifest_path": str(manifest_path)},
            ) from exc

        if not isinstance(raw, dict) or not isinstance(raw.get("videos"), list):
            raise ManifestError("manifest must be a JSON object with a 'videos' list")

        videos: list[VideoEntry] = []
        seen_paths: set[str] = set()
        for index, item in enumerate(raw["videos"]):
            if not isinstance(item, dict):
                raise ManifestError(f"videos[{index}] must be an object")
            try:
                video_id = str(item["video_id"]).strip()
                rel_path = str(item["path"]).strip()
                size = int(item["size_bytes"])
                digest = str(item["sha256"]).strip().lower()
            except (KeyError, TypeError, ValueError) as exc:
                raise ManifestError(
                    f"videos[{index}] missing/invalid video_id/path/size_bytes/sha256: {exc}"
                ) from exc
            if not video_id:
                raise ManifestError(f"videos[{index}].video_id is empty")
            if not rel_path or rel_path.startswith("/") or ".." in Path(rel_path).parts:
                raise ManifestError(
                    f"videos[{index}] has unsafe relative path: {rel_path!r}"
                )
            if rel_path in seen_paths:
                raise ManifestError(f"duplicate manifest path: {rel_path}")
            seen_paths.add(rel_path)
            if size < 0:
                raise ManifestError(f"videos[{index}].size_bytes must be >= 0")
            if not SHA256_RE.fullmatch(digest):
                raise ManifestError(
                    f"videos[{index}] sha256 must be 64 hex characters, got {digest[:16]!r}"
                )
            filename = str(item.get("filename") or Path(rel_path).name)
            known = {
                "video_id", "path", "filename", "size_bytes", "sha256",
                "camera", "location", "recorded_at", "duration_seconds", "note",
            }
            extra = {k: v for k, v in item.items() if k not in known}
            try:
                duration = int(item.get("duration_seconds", 0))
            except (TypeError, ValueError):
                duration = 0
            videos.append(
                VideoEntry(
                    video_id=video_id,
                    path=rel_path,
                    filename=filename,
                    size_bytes=size,
                    sha256=digest,
                    camera=str(item.get("camera", "")),
                    location=str(item.get("location", "")),
                    recorded_at=str(item.get("recorded_at", "")),
                    duration_seconds=duration,
                    note=str(item.get("note", "")),
                    extra=extra,
                )
            )

        return cls(
            schema_version=str(raw.get("schema_version", "?")),
            generated_at=str(raw.get("generated_at", "")),
            videos=videos,
            raw=raw,
        )


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """Return the SHA-256 digest of a file by streaming it."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def verify_cold_entry(entry: VideoEntry, cold_dir: Path, chunk_size: int = 1 << 20) -> None:
    """Full validation of a cold recording against its manifest entry.

    Checks existence, regular file, exact byte size and the full SHA-256
    digest.  Raises a RetrievalError subclass on any mismatch.
    """
    path = entry.resolve_path(cold_dir)
    if not path.exists():
        raise ColdFileMissing(
            f"cold recording for {entry.video_id} does not exist: {entry.path}",
            details={"video_id": entry.video_id, "path": entry.path,
                     "resolved": str(path)},
        )
    if not path.is_file():
        raise ColdFileMissing(
            f"cold path for {entry.video_id} is not a regular file: {entry.path}",
            details={"video_id": entry.video_id, "path": entry.path},
        )

    actual_size = path.stat().st_size
    if actual_size != entry.size_bytes:
        raise ChecksumMismatch(
            f"size mismatch for {entry.video_id}: manifest={entry.size_bytes} "
            f"actual={actual_size}",
            details={
                "video_id": entry.video_id,
                "field": "size_bytes",
                "expected": entry.size_bytes,
                "actual": actual_size,
                "path": entry.path,
            },
        )

    actual_digest = sha256_file(path, chunk_size)
    if actual_digest != entry.sha256:
        raise ChecksumMismatch(
            f"sha256 mismatch for {entry.video_id}",
            details={
                "video_id": entry.video_id,
                "field": "sha256",
                "expected": entry.sha256,
                "actual": actual_digest,
                "path": entry.path,
            },
        )
