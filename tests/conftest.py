"""Shared pytest fixtures and deterministic cold-store builders."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import make_samples  # noqa: E402
from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

MiB = 1024 * 1024


def make_spec(video_id: str, rel_path: str, size: int, seed: int, **extra) -> dict:
    spec = {
        "video_id": video_id,
        "path": rel_path,
        "size_bytes": size,
        "seed": seed,
        "camera": f"cam-{video_id}",
        "location": "test-location",
        "recorded_at": "2026-12-06T10:00:00+08:00",
        "duration_seconds": 600,
        "note": "pytest deterministic sample",
    }
    spec.update(extra)
    return spec


def build_cold_tree(cold_dir: Path, specs: list[dict], corrupt_digests: set[str] | None = None) -> dict:
    """Build a cold store; optionally rewrite manifest digests to bad values."""
    manifest = make_samples.build_cold_store(cold_dir, specs, force=True)
    if corrupt_digests:
        manifest_path = cold_dir / "manifest.json"
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        for entry in data["videos"]:
            if entry["video_id"] in corrupt_digests:
                entry["sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        manifest = data
    return manifest


def make_settings(tmp_path: Path, capacity_bytes: int = 6 * MiB, **env_overrides) -> Settings:
    env = {
        "COLD_DIR": str(tmp_path / "cold"),
        "HOT_DIR": str(tmp_path / "hot"),
        "HOT_CAPACITY_BYTES": str(capacity_bytes),
        "TTL_MIN_SECONDS": "1",
        "TTL_MAX_SECONDS": "3600",
        "REAP_INTERVAL_SECONDS": "0.05",
        "COPY_CHUNK_SIZE": str(64 * 1024),
        "DOWNLOAD_CHUNK_SIZE": str(64 * 1024),
        "LOG_LEVEL": "WARNING",
    }
    env.update({k: str(v) for k, v in env_overrides.items()})
    return Settings.from_env(env)


class Stack:
    def __init__(self, client: TestClient, app, settings: Settings, cold: Path, hot: Path,
                 specs: list[dict], manifest: dict):
        self.client = client
        self.app = app
        self.settings = settings
        self.cold = cold
        self.hot = hot
        self.specs = specs
        self.manifest = manifest

    @property
    def manager(self):
        return self.app.state.manager


@pytest.fixture
def build_stack(tmp_path: Path):
    stacks: list[Stack] = []

    def _build(specs: list[dict] | None = None, capacity_bytes: int = 6 * MiB,
               corrupt_digests: set[str] | None = None,
               env_overrides: dict | None = None) -> Stack:
        cold = tmp_path / "cold"
        hot = tmp_path / "hot"
        specs = specs if specs is not None else [
            make_spec("vid-a", "videos/a.mp4", 2 * MiB, 11),
            make_spec("vid-b", "videos/b.mp4", 4 * MiB, 22),
        ]
        manifest = build_cold_tree(cold, specs, corrupt_digests)
        settings = make_settings(tmp_path, capacity_bytes, **(env_overrides or {}))
        app = create_app(settings)
        client = TestClient(app)
        client.__enter__()
        stack = Stack(client, app, settings, cold, hot, specs, manifest)
        stacks.append(stack)
        return stack

    yield _build

    for stack in stacks:
        try:
            stack.client.__exit__(None, None, None)
        except Exception:
            pass


@pytest.fixture
def standard_stack(build_stack) -> Stack:
    return build_stack()
