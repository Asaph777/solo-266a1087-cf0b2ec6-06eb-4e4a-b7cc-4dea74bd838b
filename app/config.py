"""Runtime configuration, all overridable through environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

DEFAULT_CAPACITY_BYTES = 512 * 1024 * 1024  # 512 MiB shared hot quota
DEFAULT_TTL_MIN_SECONDS = 1
DEFAULT_TTL_MAX_SECONDS = 7 * 24 * 3600  # 7 days
DEFAULT_REAP_INTERVAL_SECONDS = 0.5
DEFAULT_COPY_CHUNK_SIZE = 1 << 20  # 1 MiB
DEFAULT_DOWNLOAD_CHUNK_SIZE = 1 << 18  # 256 KiB


@dataclass(frozen=True)
class Settings:
    cold_dir: Path
    hot_dir: Path
    manifest_path: Path
    capacity_bytes: int
    ttl_min_seconds: int
    ttl_max_seconds: int
    reap_interval_seconds: float
    copy_chunk_size: int
    download_chunk_size: int
    log_level: str

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "Settings":
        e = os.environ if env is None else env

        def _int(name: str, default: int) -> int:
            raw = e.get(name)
            if raw is None or raw == "":
                return default
            try:
                return int(raw)
            except ValueError as exc:
                raise ValueError(f"environment variable {name} must be an integer, got {raw!r}") from exc

        def _float(name: str, default: float) -> float:
            raw = e.get(name)
            if raw is None or raw == "":
                return default
            try:
                return float(raw)
            except ValueError as exc:
                raise ValueError(f"environment variable {name} must be a number, got {raw!r}") from exc

        cold_dir = Path(e.get("COLD_DIR", str(REPO_ROOT / "cold"))).expanduser()
        hot_dir = Path(e.get("HOT_DIR", str(REPO_ROOT / "hot"))).expanduser()
        manifest_path = Path(
            e.get("COLD_MANIFEST", str(cold_dir / "manifest.json"))
        ).expanduser()

        settings = cls(
            cold_dir=cold_dir,
            hot_dir=hot_dir,
            manifest_path=manifest_path,
            capacity_bytes=_int("HOT_CAPACITY_BYTES", DEFAULT_CAPACITY_BYTES),
            ttl_min_seconds=_int("TTL_MIN_SECONDS", DEFAULT_TTL_MIN_SECONDS),
            ttl_max_seconds=_int("TTL_MAX_SECONDS", DEFAULT_TTL_MAX_SECONDS),
            reap_interval_seconds=_float("REAP_INTERVAL_SECONDS", DEFAULT_REAP_INTERVAL_SECONDS),
            copy_chunk_size=_int("COPY_CHUNK_SIZE", DEFAULT_COPY_CHUNK_SIZE),
            download_chunk_size=_int("DOWNLOAD_CHUNK_SIZE", DEFAULT_DOWNLOAD_CHUNK_SIZE),
            log_level=e.get("LOG_LEVEL", "INFO").upper(),
        )
        settings.validate()
        return settings

    def validate(self) -> None:
        if self.capacity_bytes <= 0:
            raise ValueError("HOT_CAPACITY_BYTES must be positive")
        if self.ttl_min_seconds < 1:
            raise ValueError("TTL_MIN_SECONDS must be >= 1")
        if self.ttl_max_seconds < self.ttl_min_seconds:
            raise ValueError("TTL_MAX_SECONDS must be >= TTL_MIN_SECONDS")
        if self.reap_interval_seconds <= 0:
            raise ValueError("REAP_INTERVAL_SECONDS must be positive")
        if self.copy_chunk_size <= 0 or self.download_chunk_size <= 0:
            raise ValueError("chunk sizes must be positive")

        cold_resolved = self.cold_dir.resolve(strict=False)
        hot_resolved = self.hot_dir.resolve(strict=False)
        if cold_resolved == hot_resolved:
            raise ValueError(
                f"COLD_DIR and HOT_DIR must be distinct directories (both {cold_resolved})"
            )
        # The startup reconciliation wipes HOT_DIR contents, so it must never
        # overlap the immutable cold store (in either direction).
        if hot_resolved.is_relative_to(cold_resolved) or cold_resolved.is_relative_to(hot_resolved):
            raise ValueError(
                "HOT_DIR must not be inside COLD_DIR (or vice versa): "
                f"cold={cold_resolved}, hot={hot_resolved}"
            )

    def ttl_bounds(self) -> tuple[int, int]:
        return self.ttl_min_seconds, self.ttl_max_seconds
