"""FastAPI application factory and lifespan wiring for NoodleScraper."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from noodlescraper.config import Settings, load_settings
from noodlescraper.scrapers.unified import UnifiedScraper
from noodlescraper.web.api import api_router, get_scraper
from noodlescraper.web.routes import render_error, web_router

logger = logging.getLogger(__name__)

__all__ = ["app", "create_app", "get_scraper"]

_STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


def _is_api_request(request: Request) -> bool:
    path = request.url.path
    return path.startswith(("/api/", "/stream/")) or path in ("/api", "/health")


def create_app(settings: Settings | None = None) -> FastAPI:
    """Create and configure a FastAPI application with lifespan-managed UnifiedScraper."""
    resolved_settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        scraper = UnifiedScraper(resolved_settings)
        application.state.scraper = scraper
        if not resolved_settings.disable_bg_refresh:
            scraper.start_background_refresh()
        try:
            yield
        finally:
            await scraper.close()

    application = FastAPI(
        title="NoodleScraper",
        description="Triple-aggregator video search, player, stream proxy, and mirror prober",
        lifespan=lifespan,
    )

    application.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    application.include_router(web_router)
    application.include_router(api_router)

    @application.exception_handler(StarletteHTTPException)
    async def http_exception_handler(
        request: Request,
        exc: StarletteHTTPException,
    ) -> Response:
        if _is_api_request(request):
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})
        message = (
            exc.detail
            if isinstance(exc.detail, str) and exc.detail
            else "The requested page could not be found."
        )
        return render_error(request, status_code=exc.status_code, message=message)

    @application.exception_handler(Exception)
    async def unhandled_exception_handler(
        request: Request,
        exc: Exception,
    ) -> Response:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        if _is_api_request(request):
            return JSONResponse(status_code=500, content={"detail": "Internal server error"})
        return render_error(
            request,
            status_code=500,
            message="An unexpected error occurred — please try again.",
        )

    return application


app = create_app()
