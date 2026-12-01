import asyncio
from contextlib import asynccontextmanager

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.disc_operations import router as disc_router
from api.job_operations import router as job_router
from api.naming_operations import router as naming_router
from api.tmdb_operations import router as tmdb_router
from config.settings import settings
from db.database import Base, engine
from services.job_manager import job_manager
from service_auth import ServiceTokenMiddleware
from homelab_logging import setup_logging, get_logger, CorrelationMiddleware
from homelab_logging.config import LoggingConfig

setup_logging(LoggingConfig(project="disc-ripper-service", service="backend"))
logger = get_logger(__name__)


def _migrate_db():
    """Add new columns to existing DB tables without alembic."""
    from sqlalchemy import text
    new_columns = [
        ("log_path", "TEXT"),
        ("catalog_disc_id", "TEXT"),
        ("title_content_types", "TEXT"),
        ("tmdb_id", "INTEGER"),
        ("scan_id", "VARCHAR"),
        ("scan_link", "VARCHAR"),
        ("fingerprint", "VARCHAR"),
        ("title_declarations", "JSON"),
        ("rip_started_at", "DATETIME"),
        ("rip_finished_at", "DATETIME"),
        ("delivered_at", "DATETIME"),
        ("manifest_path", "TEXT"),
        ("library_sync_state", "VARCHAR"),
        ("library_sync_error", "TEXT"),
        ("delivery_started_at", "DATETIME"),
        ("resume_delivery", "BOOLEAN"),
    ]
    with engine.connect() as conn:
        existing = {
            row[1]
            for row in conn.execute(text("PRAGMA table_info(rip_jobs)")).fetchall()
        }
        for col_name, col_type in new_columns:
            if col_name not in existing:
                conn.execute(text(f"ALTER TABLE rip_jobs ADD COLUMN {col_name} {col_type}"))
                conn.commit()
                logger.info("migrate_add_column", table="rip_jobs", column=col_name)

        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS job_analysis (
                id TEXT PRIMARY KEY,
                job_id TEXT NOT NULL REFERENCES rip_jobs(id),
                created_at DATETIME,
                error_type TEXT,
                error_summary TEXT,
                suggested_fix TEXT,
                claude_prompt TEXT,
                full_analysis TEXT,
                model_used TEXT,
                log_path TEXT
            )
        """))
        conn.commit()


def _warn_if_no_service_token() -> bool:
    """Log one warning when RIPPER_SERVICE_TOKEN is unset. True if it warned."""
    if settings.service_token:
        return False
    logger.warning(
        "service_token_not_set",
        message=(
            "RIPPER_SERVICE_TOKEN is not set: every route is open to anyone who "
            "can reach this port, and calls to my-media-manager carry no token. "
            "Set the same value here and in the my-media-manager host's .env."
        ),
    )
    return True


@asynccontextmanager
async def lifespan(app: FastAPI):
    _warn_if_no_service_token()
    Base.metadata.create_all(bind=engine)
    _migrate_db()
    recovered = job_manager.recover_stale_jobs()
    if recovered:
        logger.warning("stale_jobs_recovered", count=recovered)
    queued = len(job_manager.list_jobs(status="queued"))
    if queued:
        logger.info("queued_jobs_resumed", count=queued)
    # The worker drains jobs still queued from before the restart, in order.
    worker = asyncio.create_task(job_manager.run_worker())
    sync_worker = asyncio.create_task(job_manager.run_sync_worker())
    yield
    for task in (worker, sync_worker):
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Disc Ripper Service", version="1.0.0", lifespan=lifespan)

# Middleware added later wraps the ones added earlier, so a request passes
# Correlation -> CORS -> ServiceToken -> routes. The token check is innermost so
# CORS preflights are answered (and 401s carry CORS headers) for allowed origins.

# Every path except /health needs RIPPER_SERVICE_TOKEN when it is set.
app.add_middleware(ServiceTokenMiddleware)

# No cross-origin browser access unless CORS_ALLOWED_ORIGINS names an origin.
# my-media-manager reaches this API server-side and needs no entry.
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Binds correlation_id/session_id to contextvars for the request lifetime so every
# log line emitted while handling this request carries the same searchable ID.
app.add_middleware(CorrelationMiddleware)

app.include_router(disc_router)
app.include_router(job_router)
app.include_router(tmdb_router)
app.include_router(naming_router)


@app.get("/")
async def root():
    """What this service is. Ripping is driven from my-media-manager's Rip
    page (or any client of this API); there is no built-in page."""
    return {
        "name": "disc-ripper-service",
        "version": app.version,
        "health": "/health",
        "docs": "/docs",
    }


@app.get("/health")
async def health():
    return {"status": "ok"}


if __name__ == "__main__":
    uvicorn.run("main:app", host=settings.host, port=settings.port, reload=False)
