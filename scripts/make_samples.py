#!/usr/bin/env python3
"""Generate local cold-storage sample footage and its size/checksum manifest.

The samples are deterministic, byte-accurate stand-ins for camera recordings
(opaque blobs with an ``.mp4`` name).  The retrieval API treats the cold store
as an immutable source of truth and verifies every byte against
``cold/manifest.json`` before issuing a download link.

Usage:
    python3 scripts/make_samples.py [--cold-dir COLD] [--force]

The default cold directory is ``<repo>/cold``.  Running this script again with
the same arguments reproduces identical files and digests.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import struct
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]

# Canonical sample set.  Sizes are chosen so the default Compose quota
# (HOT_CAPACITY_BYTES=12 MiB) can demonstrate shared-capacity rejection:
# 8 + 4 = 12 MiB fills the quota, a third retrieval is rejected.
SAMPLE_SPECS: list[dict[str, Any]] = [
    {
        "video_id": "cam-east-01-20261206-0800",
        "path": "videos/cam-east-01-20261206-0800.mp4",
        "camera": "东门东侧球机",
        "location": "园区东门 / 东侧通道",
        "recorded_at": "2026-12-06T08:00:00+08:00",
        "duration_seconds": 3600,
        "size_bytes": 1 * 1024 * 1024,
        "seed": 0xEA570001,
        "note": "早高峰东门人员通行录像（冷存样例，确定性模拟字节）",
    },
    {
        "video_id": "cam-west-02-20261206-0900",
        "path": "videos/cam-west-02-20261206-0900.mp4",
        "camera": "西门西侧枪机",
        "location": "园区西门 / 货运通道",
        "recorded_at": "2026-12-06T09:00:00+08:00",
        "duration_seconds": 1800,
        "size_bytes": 4 * 1024 * 1024,
        "seed": 0xCA570002,
        "note": "上午西门货车进出录像（冷存样例，确定性模拟字节）",
    },
    {
        "video_id": "cam-gate-03-20261206-1000",
        "path": "videos/cam-gate-03-20261206-1000.mp4",
        "camera": "正门闸机云台",
        "location": "园区正门 / 闸机广场",
        "recorded_at": "2026-12-06T10:00:00+08:00",
        "duration_seconds": 7200,
        "size_bytes": 8 * 1024 * 1024,
        "seed": 0x6A7E0003,
        "note": "正门闸机广场两小时录像（冷存样例，确定性模拟字节，可用于长下载计时演示）",
    },
]

MAGIC = b"COLD-SAMPLE-VIDEO\x00"
HEADER_FIXED = 64  # magic + fixed fields


def _payload_block(seed: int, block_index: int, block_size: int) -> bytes:
    """Deterministic pseudo-random block: sha256(seed||index||len) stream."""
    h = hashlib.sha256()
    h.update(struct.pack(">QI", seed & 0xFFFFFFFFFFFFFFFF, block_index & 0xFFFFFFFF))
    h.update(struct.pack(">I", block_size))
    digest = h.digest()
    repeats = (block_size + len(digest) - 1) // len(digest)
    return (digest * repeats)[:block_size]


def build_sample_file(path: Path, spec: dict[str, Any]) -> None:
    """Write exactly ``spec['size_bytes']`` deterministic bytes to ``path``."""
    size = int(spec["size_bytes"])
    path.parent.mkdir(parents=True, exist_ok=True)

    meta = {
        "magic": "COLD-SAMPLE-VIDEO",
        "video_id": spec["video_id"],
        "camera": spec["camera"],
        "recorded_at": spec["recorded_at"],
        "duration_seconds": spec["duration_seconds"],
        "seed": spec["seed"],
        "payload": "deterministic-sha256-stream-v1",
    }
    meta_bytes = json.dumps(meta, ensure_ascii=False, sort_keys=True).encode("utf-8")
    header = MAGIC + struct.pack(">I", len(meta_bytes)) + meta_bytes
    # Pad header to a multiple of 4KiB so the payload starts page-aligned.
    header_len = (len(header) + 4095) // 4096 * 4096
    header = header + b"\x00" * (header_len - len(header))
    if header_len > size:
        raise ValueError(f"sample header larger than requested size for {spec['video_id']}")

    chunk = 1 << 20
    with path.open("wb") as f:
        f.write(header)
        remaining = size - header_len
        block_index = 0
        while remaining > 0:
            n = min(chunk, remaining)
            f.write(_payload_block(int(spec["seed"]), block_index, n))
            remaining -= n
            block_index += 1
        f.flush()


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            block = f.read(chunk_size)
            if not block:
                break
            h.update(block)
    return h.hexdigest()


def build_cold_store(cold_dir: Path, specs: list[dict[str, Any]] | None = None,
                     force: bool = True) -> dict[str, Any]:
    cold_dir = cold_dir.resolve()
    videos_dir = cold_dir / "videos"
    videos_dir.mkdir(parents=True, exist_ok=True)
    specs = specs if specs is not None else SAMPLE_SPECS

    manifest_videos: list[dict[str, Any]] = []
    for spec in specs:
        rel = spec["path"]
        target = cold_dir / rel
        if target.exists() and not force:
            raise FileExistsError(f"{target} already exists (use --force to overwrite)")
        build_sample_file(target, spec)
        digest = sha256_file(target)
        actual_size = target.stat().st_size
        if actual_size != int(spec["size_bytes"]):
            raise RuntimeError(f"size mismatch for {rel}: {actual_size} != {spec['size_bytes']}")
        entry = {k: v for k, v in spec.items()}
        entry["filename"] = Path(rel).name
        entry["size_bytes"] = actual_size
        entry["sha256"] = digest
        manifest_videos.append(entry)

    manifest = {
        "schema_version": "1",
        "kind": "cold-storage-manifest",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "generator": "scripts/make_samples.py",
        "storage": "local-filesystem",
        "note": "冷存样例清单：size_bytes 为字节数，sha256 为整文件摘要；取回申请时做完整校验。",
        "videos": manifest_videos,
    }
    manifest_path = cold_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                             encoding="utf-8")
    return manifest


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cold-dir", type=Path, default=REPO_ROOT / "cold",
                        help="cold store directory (default: <repo>/cold)")
    parser.add_argument("--no-force", action="store_true",
                        help="fail if sample files already exist")
    args = parser.parse_args()

    manifest = build_cold_store(args.cold_dir, force=not args.no_force)
    print(f"Cold store written to {args.cold_dir}")
    for v in manifest["videos"]:
        print(f"  {v['video_id']:<32} {v['size_bytes']:>9,} B  sha256={v['sha256'][:16]}...  {v['path']}")
    print(f"Manifest: {args.cold_dir / 'manifest.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
