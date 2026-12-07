"""Request/response schemas."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, AliasChoices


class RetrievalCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    video_id: str = Field(min_length=1, max_length=128, description="冷存清单中的录像 ID")
    ttl_seconds: int = Field(
        ge=1,
        le=604800,
        validation_alias=AliasChoices(
            "ttl_seconds",
            "ttl",
            "download_ttl_seconds",
            "link_ttl_seconds",
            "duration_seconds",
            "validity_seconds",
        ),
        description="下载链接可下载时长（秒），自链接签发时刻起计时；到期拒绝新下载。"
        " 兼容别名：ttl / download_ttl_seconds / link_ttl_seconds / duration_seconds / validity_seconds",
    )


class VideoOut(BaseModel):
    video_id: str
    filename: str
    path: str
    size_bytes: int
    sha256: str
    camera: str = ""
    location: str = ""
    recorded_at: str = ""
    duration_seconds: int = 0
    note: str = ""


class RetrievalOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    retrieval_id: str
    copy_id: str
    video_id: str
    filename: str
    size_bytes: int
    sha256: str
    ttl_seconds: int
    status: str
    copy_status: str = ""
    links_on_copy: int = 1
    issued_at: str | None = None
    created_at: str
    expires_at: str | None = None
    expires_in_seconds: float | None = None
    expired: bool = False
    active_downloads: int = 0
    download_count: int = 0
    copy_active_downloads: int = 0
    copy_download_count: int = 0
    bytes_copied: int = 0
    copy_progress: float = 1.0
    error: str | None = None
    deleted_at: str | None = None
    released_bytes: int = 0
    download_url: str
    download_url_absolute: str | None = None


class CopyOut(BaseModel):
    model_config = ConfigDict(extra="allow")

    copy_id: str
    video_id: str
    filename: str
    size_bytes: int
    sha256: str
    status: str
    created_at: str
    ready_at: str | None = None
    deleted_at: str | None = None
    bytes_copied: int = 0
    copy_progress: float = 1.0
    active_downloads: int = 0
    download_count: int = 0
    link_count: int = 0
    live_link_count: int = 0
    links: list[str] = Field(default_factory=list)
    released_bytes: int = 0
    error: str | None = None


class CopyListOut(BaseModel):
    count: int
    copies: list[CopyOut]


class VideoListOut(BaseModel):
    cold_dir: str
    manifest_generated_at: str = ""
    count: int
    videos: list[VideoOut]


class RetrievalListOut(BaseModel):
    count: int
    retrievals: list[RetrievalOut]


class CapacityOut(BaseModel):
    limit_bytes: int
    reserved_bytes: int
    available_bytes: int
    reservation_count: int
    reservations: dict[str, int] = Field(default_factory=dict)


class HealthOut(BaseModel):
    status: str
    service: str
    version: str
    capacity: CapacityOut
    active_retrievals: int


class ReapItem(BaseModel):
    copy_id: str
    video_id: str | None = None
    size_bytes: int | None = None
    released_bytes: int | None = None
    deleted_at: str | None = None
    active_downloads: int | None = None
    delete_error: str | None = None


class ReapReportOut(BaseModel):
    deleted_count: int
    active_waited_count: int
    deleted: list[ReapItem]
    still_active: list[ReapItem]
