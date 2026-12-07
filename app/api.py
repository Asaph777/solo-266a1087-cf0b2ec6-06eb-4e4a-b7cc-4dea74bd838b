"""HTTP API routes for cold-to-hot retrieval."""

from __future__ import annotations

import logging
import mimetypes
from urllib.parse import quote

import anyio
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse

from .errors import HotCopyUnreadable
from .schemas import (
    CapacityOut,
    CopyListOut,
    CopyOut,
    ReapReportOut,
    RetrievalCreate,
    RetrievalListOut,
    RetrievalOut,
    VideoListOut,
    VideoOut,
)
from .sessions import SessionManager

logger = logging.getLogger("cold-retrieval.api")

router = APIRouter(prefix="/api", tags=["retrieval"])


def get_manager(request: Request) -> SessionManager:
    return request.app.state.manager


def _absolute_url(request: Request, relative: str) -> str:
    return str(request.base_url).rstrip("/") + relative


def _retrieval_out(session, request: Request) -> RetrievalOut:
    snapshot = session.snapshot()
    snapshot["download_url_absolute"] = _absolute_url(request, snapshot["download_url"])
    return RetrievalOut.model_validate(snapshot)


@router.get("/videos", response_model=VideoListOut, summary="列出冷存清单中的录像")
def list_videos(request: Request) -> VideoListOut:
    manager: SessionManager = get_manager(request)
    settings = request.app.state.settings
    videos = [VideoOut(**entry.to_public()) for entry in manager.manifest.videos]
    return VideoListOut(
        cold_dir=str(settings.cold_dir),
        manifest_generated_at=manager.manifest.generated_at,
        count=len(videos),
        videos=videos,
    )


@router.get("/videos/{video_id}", response_model=VideoOut, summary="查询单个冷存录像的大小与摘要")
def get_video(video_id: str, request: Request) -> VideoOut:
    manager = get_manager(request)
    return VideoOut(**manager.manifest.require(video_id).to_public())


@router.post(
    "/retrievals",
    response_model=RetrievalOut,
    status_code=201,
    summary="申请取回：复用同录像的可用副本/进行中的取回，校验通过后签发独立计时的下载链接",
)
def create_retrieval(payload: RetrievalCreate, request: Request) -> RetrievalOut:
    manager = get_manager(request)
    # Blocking verification + copy run in FastAPI's worker thread pool because
    # this is a plain `def` endpoint; concurrent requests proceed in parallel.
    # Requests for a recording that already has a usable (or in-flight) copy
    # share that copy: no extra quota, one cold->hot transfer, one cold-side
    # verification — each request still gets its own link and TTL.
    session = manager.start_retrieval(payload.video_id, payload.ttl_seconds)
    return _retrieval_out(session, request)


@router.get(
    "/copies",
    response_model=CopyListOut,
    summary="列出全部热盘副本（一个副本可被多条下载链接共享）",
)
def list_copies(request: Request) -> CopyListOut:
    manager = get_manager(request)
    items = [CopyOut.model_validate(copy.snapshot()) for copy in manager.list_copies()]
    return CopyListOut(count=len(items), copies=items)


@router.get(
    "/copies/{copy_id}",
    response_model=CopyOut,
    summary="查询单个热盘副本（状态、链接数、活动下载数、清理状态）",
)
def get_copy(copy_id: str, request: Request) -> CopyOut:
    manager = get_manager(request)
    return CopyOut.model_validate(manager.get_copy(copy_id).snapshot())


@router.get("/retrievals", response_model=RetrievalListOut, summary="列出全部取回会话")
def list_retrievals(request: Request) -> RetrievalListOut:
    manager = get_manager(request)
    items = [_retrieval_out(s, request) for s in manager.list_sessions()]
    return RetrievalListOut(count=len(items), retrievals=items)


@router.get(
    "/retrievals/{retrieval_id}",
    response_model=RetrievalOut,
    summary="查询取回链接状态（剩余有效期、活动下载数、所属副本、清理状态）",
)
def get_retrieval(retrieval_id: str, request: Request) -> RetrievalOut:
    manager = get_manager(request)
    return _retrieval_out(manager.get_session(retrieval_id), request)


@router.post(
    "/admin/reap",
    response_model=ReapReportOut,
    summary="立即执行一次到期回收（运维/自测用，后台也会周期性执行）",
)
def admin_reap(request: Request) -> ReapReportOut:
    manager = get_manager(request)
    return ReapReportOut.model_validate(manager.reap_once().to_dict())


def _release(retrieval_id: str, request: Request) -> RetrievalOut:
    manager = get_manager(request)
    return _retrieval_out(manager.release_now(retrieval_id), request)


@router.delete(
    "/retrievals/{retrieval_id}",
    response_model=RetrievalOut,
    summary="主动释放：令该链接立即到期；副本等所有链接失效且在途下载结束后再删除",
)
def delete_retrieval(retrieval_id: str, request: Request) -> RetrievalOut:
    return _release(retrieval_id, request)


@router.post(
    "/retrievals/{retrieval_id}/release",
    response_model=RetrievalOut,
    summary="主动释放（DELETE 的 POST 别名）",
)
def release_retrieval(retrieval_id: str, request: Request) -> RetrievalOut:
    return _release(retrieval_id, request)


async def _stream_hot_file(file_obj, manager: SessionManager, retrieval_id: str,
                            chunk_size: int):
    """Yield file chunks and always account for the finished download."""
    try:
        while True:
            chunk = await anyio.to_thread.run_sync(file_obj.read, chunk_size)
            if not chunk:
                break
            yield chunk
    finally:
        # Shield cleanup from client-disconnect cancellation so the active
        # download count is always decremented and reaping can proceed.
        with anyio.CancelScope(shield=True):
            try:
                await anyio.to_thread.run_sync(file_obj.close)
            finally:
                await anyio.to_thread.run_sync(manager.download_finished, retrieval_id)


@router.get(
    "/retrievals/{retrieval_id}/download",
    summary="下载热盘副本（链接在有效期内可反复使用；到期后新请求返回 410）",
)
async def download_retrieval(retrieval_id: str, request: Request):
    manager = get_manager(request)
    settings = request.app.state.settings

    # Admission happens BEFORE the response starts.  A request admitted while
    # the link is valid is allowed to finish even if the TTL elapses mid-stream.
    session = manager.admit_download(retrieval_id)

    try:
        file_obj = await anyio.to_thread.run_sync(open, session.final_path, "rb")
    except OSError as exc:
        await anyio.to_thread.run_sync(manager.download_finished, retrieval_id)
        raise HotCopyUnreadable(
            f"hot copy for retrieval {retrieval_id} is unreadable: {exc}",
            details={"retrieval_id": retrieval_id, "path": str(session.final_path)},
        ) from exc

    media_type = mimetypes.guess_type(session.filename)[0] or "application/octet-stream"
    ascii_filename = session.filename.encode("ascii", "ignore").decode("ascii") or "video.mp4"
    quoted = quote(session.filename, safe="")
    headers = {
        "Content-Length": str(session.size_bytes),
        "Content-Type": media_type,
        "Content-Disposition": (
            f'attachment; filename="{ascii_filename}"; filename*=UTF-8\'\'{quoted}'
        ),
        "Cache-Control": "no-store",
        "X-Content-SHA256": session.sha256,
        "X-Retrieval-Id": session.id,
        "X-Copy-Id": session.copy_id,
        "X-Link-Expires-At": session.expires_at or "",
    }
    return StreamingResponse(
        _stream_hot_file(file_obj, manager, retrieval_id, settings.download_chunk_size),
        status_code=200,
        media_type=media_type,
        headers=headers,
    )


def capacity_snapshot(manager: SessionManager) -> CapacityOut:
    return CapacityOut.model_validate(manager.capacity.snapshot().to_dict())
