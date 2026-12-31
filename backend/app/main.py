from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.exceptions import RequestValidationError
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse

import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4

from loguru import logger
from sqlalchemy import select

from app.core.database import SessionLocal
from app.models import User
from app.services.security import hash_password
from app.services.manual_login import ManualLoginManager

from app.api.router import router as api_router
from app.core.config import settings
from app.core.logging import setup_logging
from app.core.transient import UpstreamStatusError
from app.core.error_handlers import (
    generic_exception_handler,
    request_validation_handler,
    upstream_status_handler,
    value_error_handler,
)


setup_logging()

@asynccontextmanager
async def lifespan(_app: FastAPI):
    await seed_default_super_admin()
    await ensure_search_indexes()
    try:
        yield
    finally:
        await ManualLoginManager.close_all()


app = FastAPI(title=settings.PROJECT_NAME, version=settings.VERSION, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from fastapi.exceptions import RequestValidationError

app.add_exception_handler(RequestValidationError, request_validation_handler)
app.add_exception_handler(Exception, generic_exception_handler)
app.add_exception_handler(ValueError, value_error_handler)
app.add_exception_handler(UpstreamStatusError, upstream_status_handler)
app.add_exception_handler(
    RequestValidationError,
    lambda req, exc: JSONResponse(
        status_code=422,
        content={"detail": jsonable_encoder(exc.errors())},
    ),
)

app.include_router(api_router)


async def seed_default_super_admin():
    async with SessionLocal() as db:
        result = await db.scalar(select(User).where(User.role == "super_admin"))
        if result is None:
            user = User(
                id=str(uuid4()),
                username="admin",
                email="admin@novelhub.local",
                password_hash=hash_password("admin"),
                role="super_admin",
            )
            db.add(user)
            await db.commit()
            logger.info("Default super admin created: admin / admin")
        else:
            logger.info("Super admin already exists, skipping seed.")
        from app.services.auto_categorize import AutoCategorizationService
        await AutoCategorizationService.ensure_default_categories(db)


async def ensure_search_indexes():
    """Create Meilisearch indexes on startup so stats/search do not 404."""
    try:
        from app.services.search import search_service

        search_service.ensure_indexes()
    except Exception as exc:
        logger.warning("Search index initialization failed: {}", exc)
        return

    # ``books.kind`` decides whether a search stays on /novels or /comics, and
    # the index predates the field.  Backfill it in the background so startup is
    # not blocked; the probe inside makes this a no-op on later restarts.
    async def _backfill_kinds() -> None:
        try:
            await search_service.sync_book_kinds()
        except Exception as exc:  # pragma: no cover - startup best effort
            logger.warning("Search kind backfill failed: {}", exc)

    asyncio.create_task(_backfill_kinds())

    # The derived gram fields (``services/search_ngrams.py``) are what let a
    # metadata search see every match instead of the engine's first
    # ``maxTotalHits``.  A search cannot use them until *every* document carries
    # them, so this walks the library once and is a no-op afterwards.
    async def _backfill_grams() -> None:
        try:
            await search_service.sync_book_grams()
        except Exception as exc:  # pragma: no cover - startup best effort
            logger.warning("Search gram backfill failed: {}", exc)

    asyncio.create_task(_backfill_grams())


@app.get("/")
async def root():
    return {"project": settings.PROJECT_NAME, "status": "running"}


@app.get("/health")
async def health():
    return {"status": "ok"}
