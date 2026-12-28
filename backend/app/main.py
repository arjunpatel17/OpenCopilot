import asyncio
import ctypes
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager, suppress
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from starlette.middleware.base import BaseHTTPMiddleware
from app.config import settings
from app.routers import agents, skills, chat, files, telegram, logs, cron, higgsfield
from app.services import blob_storage
from app.logging_config import setup_logging, request_id_var

setup_logging(log_level=settings.log_level)
logger = logging.getLogger(__name__)


def _hide_process_secrets() -> None:
    """Keep agents from reading this process's environment.

    Agents run as the same user, so on Linux they could otherwise read the
    app's secrets from /proc and answer their own approval requests.
    """
    if sys.platform == "linux":
        PR_SET_DUMPABLE = 4
        ctypes.CDLL(None).prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)


async def _background_startup() -> None:
    """Heavy startup work, moved off the request-serving critical path.

    Running blob restore/sync and Copilot model discovery *inside* the lifespan
    (before ``yield``) blocked uvicorn from reporting "application startup
    complete", so the server never began accepting connections. With thousands
    of files in blob storage the restore alone took ~1 minute, which exceeded
    the Azure Container Apps startup-probe budget — the container was marked
    unhealthy and killed, then restarted, re-running the same slow startup in an
    unrecoverable crash loop.

    Doing this work in a background task lets the server bind and pass the
    startup probe immediately; the workspace files and discovered model list
    populate shortly after. ``get_models()`` returns the built-in default list
    until discovery finishes.
    """
    # Restore workspace from blob and push deploy-managed files back. These are
    # synchronous (blocking) I/O calls, so run them in a worker thread to avoid
    # stalling the event loop.
    try:
        restored = await asyncio.to_thread(blob_storage.restore_workspace_from_storage)
        if restored:
            logger.info("Restored %d files from blob storage", restored)
    except Exception:
        logger.exception("Failed to restore workspace from blob storage")
    finally:
        blob_storage.restore_finished.set()
    try:
        synced = await asyncio.to_thread(blob_storage.sync_workspace_to_storage)
        if synced:
            logger.info("Synced %d workspace files to blob storage", synced)
    except Exception:
        logger.exception("Failed to sync workspace to blob storage")

    # Discover models from the authenticated Copilot catalog (no LLM query).
    try:
        from app.services.copilot import discover_models
        models = await discover_models()
        logger.info("Discovered %d model groups at startup", len(models))
    except Exception:
        logger.exception("Model discovery failed at startup, using defaults")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Log startup configuration (redact secrets)
    logger.info(
        "OpenCopilot starting",
        extra={
            "workspace_dir": settings.workspace_dir,
            "auth_enabled": settings.auth_enabled,
            "cors_origins": settings.cors_origins,
            "model": settings.copilot_model,
            "reasoning_effort": settings.copilot_reasoning_effort,
            "telegram_configured": bool(settings.telegram_bot_token),
            "blob_storage_configured": bool(settings.azure_storage_connection_string),
        },
    )
    _hide_process_secrets()
    # Kick off heavy startup work in the background so the server can bind and
    # begin serving (and pass the Container Apps startup probe) immediately.
    blob_storage.restore_finished = asyncio.Event()
    startup_task = asyncio.create_task(_background_startup())
    # Drains the agent run queue; also what holds the replica open during a run.
    from app.services.cron_runner import consumer_loop
    consumer_task = asyncio.create_task(consumer_loop())
    yield
    # Shutdown: cancel background tasks if they're still running.
    for task in (startup_task, consumer_task):
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    logger.info("OpenCopilot shutting down")


app = FastAPI(
    title="OpenCopilot API",
    description="Run GitHub Copilot agents and commands via REST/WebSocket API",
    version="1.0.0",
    lifespan=lifespan,
)

if settings.cors_origins:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials="*" not in settings.cors_origins,
        allow_methods=["*"],
        allow_headers=["*"],
    )


class _SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        return response


class _RequestLoggingMiddleware(BaseHTTPMiddleware):
    """Assigns a unique request ID and logs each request with timing."""

    async def dispatch(self, request: Request, call_next):
        req_id = request.headers.get("X-Request-ID", uuid.uuid4().hex[:12])
        request_id_var.set(req_id)

        start = time.monotonic()
        response = None
        try:
            response = await call_next(request)
            return response
        except Exception:
            logger.exception(
                "Unhandled request error",
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "status_code": 500,
                    "duration_ms": round((time.monotonic() - start) * 1000),
                },
            )
            raise
        finally:
            status = response.status_code if response else 500
            duration = round((time.monotonic() - start) * 1000)
            # Skip noisy health checks and static files
            path = request.url.path
            if path not in ("/api/health",) and not path.startswith("/css/") and not path.startswith("/js/"):
                logger.info(
                    "%s %s %d %dms",
                    request.method, path, status, duration,
                    extra={
                        "method": request.method,
                        "path": path,
                        "status_code": status,
                        "duration_ms": duration,
                    },
                )
            if response:
                response.headers["X-Request-ID"] = req_id


app.add_middleware(_SecurityHeadersMiddleware)
app.add_middleware(_RequestLoggingMiddleware)

@app.get("/api/health")
async def health():
    return {"status": "ok"}

@app.get("/api/models")
async def list_models():
    from app.services.copilot import discover_models
    return await discover_models()

app.include_router(agents.router)
app.include_router(skills.router)
app.include_router(chat.router)
app.include_router(files.router)
app.include_router(telegram.router)
app.include_router(logs.router)
app.include_router(cron.router)
app.include_router(higgsfield.router)

# Serve frontend static files (must be last — catches all unmatched routes)
frontend_dir = Path(__file__).parent.parent.parent / "frontend"
if frontend_dir.exists():
    app.mount("/", StaticFiles(directory=str(frontend_dir), html=True), name="frontend")
