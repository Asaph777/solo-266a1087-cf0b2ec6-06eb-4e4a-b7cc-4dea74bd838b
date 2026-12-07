"""FastAPI application factory and ASGI entrypoint."""

from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from typing import AsyncIterator

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import __version__
from .api import capacity_snapshot, router
from .config import Settings
from .errors import RetrievalError
from .manifest import ColdManifest
from .sessions import SessionManager, reaper_loop, utc_now_iso

logger = logging.getLogger("cold-retrieval")


def _configure_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    _configure_logging(settings.log_level)

    manifest = ColdManifest.load(settings.manifest_path)
    manager = SessionManager(settings, manifest)
    # Wipe orphaned hot cache from earlier processes before serving.
    manager.reconcile_hot_dir()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        stop_event = threading.Event()
        reaper = threading.Thread(
            target=reaper_loop,
            args=(manager, settings.reap_interval_seconds, stop_event),
            name="retrieval-reaper",
            daemon=True,
        )
        reaper.start()
        app.state.reaper_stop = stop_event
        logger.info(
            "cold-retrieval API ready: cold=%s hot=%s cap=%d bytes ttl=[%d,%d]s",
            settings.cold_dir, settings.hot_dir, settings.capacity_bytes,
            settings.ttl_min_seconds, settings.ttl_max_seconds,
        )
        try:
            yield
        finally:
            stop_event.set()
            reaper.join(timeout=5)
            logger.info("cold-retrieval API stopped")

    app = FastAPI(
        title="Cold-to-Hot Video Retrieval API",
        version=__version__,
        description=(
            "值班事故排查：把冷存录像完整校验后取回热盘。同一录像共享一份热盘副本"
            "（进行中的取回也被共用），每次申请签发独立计时、可反复使用的下载链接；"
            "链接到期或释放后立即拒绝新下载，进行中的下载可读完；副本在所有链接失效"
            "且在途下载结束后才删除，确认删除后归还共享字节配额。"
        ),
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.manager = manager

    @app.exception_handler(RetrievalError)
    async def _retrieval_error_handler(request: Request, exc: RetrievalError) -> JSONResponse:
        logger.info("API error %s on %s %s: %s", exc.code, request.method,
                    request.url.path, exc.message)
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(Exception)
    async def _unexpected_error_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={"error": "internal_error", "message": "unexpected server error"},
        )

    @app.get("/healthz", tags=["meta"], summary="健康检查与热盘容量台账")
    async def healthz() -> dict:
        active_links = sum(
            1 for s in manager.list_sessions()
            if s.status == "ready" or s.status == "copying" or s.status == "deleting"
        )
        active_copies = sum(
            1 for c in manager.list_copies()
            if c.status in ("copying", "ready", "deleting")
        )
        return {
            "status": "ok",
            "service": "cold-retrieval-api",
            "version": __version__,
            "time": utc_now_iso(),
            "cold_dir": str(settings.cold_dir),
            "hot_dir": str(settings.hot_dir),
            "capacity": capacity_snapshot(manager).model_dump(),
            "active_retrievals": active_links,
            "hot_copies": active_copies,
        }

    app.include_router(router)
    return app


# Module-level ASGI application: ``uvicorn app.main:app``
app = create_app()
