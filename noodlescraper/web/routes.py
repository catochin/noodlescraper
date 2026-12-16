"""HTML web routes and Jinja2 rendering helpers for NoodleScraper."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, cast
from urllib.parse import urlencode

from fastapi import APIRouter, Query, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from noodlescraper.scrapers.porno365 import DEFAULT_PORNO365_CATEGORIES
from noodlescraper.scrapers.studentki import DEFAULT_CATEGORIES
from noodlescraper.scrapers.unified import UnifiedScraper
from noodlescraper.web.api import (
    VALID_SEARCH_SOURCES,
    VALID_VIDEO_SOURCES,
    ScraperDep,
    is_valid_browse_path,
    is_valid_video_id,
)

logger = logging.getLogger(__name__)

web_router = APIRouter()

_TEMPLATES_DIR = Path(__file__).resolve().parent.parent.parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))


def url_for_with_params(request: Request, name: str, **params: Any) -> str:
    """Build a route URL with non-empty query parameters appended."""
    base_url = request.url_for(name)
    filtered = {k: v for k, v in params.items() if v is not None and v != ""}
    if filtered:
        return f"{base_url}?{urlencode(filtered)}"
    return str(base_url)


_JINJA_GLOBALS: dict[str, Any] = {
    "max": max,
    "min": min,
    "now": datetime.now,
    "url_for_with_params": url_for_with_params,
    "studentki_categories": DEFAULT_CATEGORIES,
    "porno365_categories": DEFAULT_PORNO365_CATEGORIES,
}
templates.env.globals.update(_JINJA_GLOBALS)


def _render(
    request: Request,
    name: str,
    context: dict[str, Any],
    status_code: int = 200,
) -> Response:
    """Render a Jinja2 template with shared mirror badges and navigation context."""
    scraper: UnifiedScraper | None = getattr(request.app.state, "scraper", None)
    badges = scraper.get_mirror_badges() if scraper is not None else {}
    any_multiple = any(bool(badge.get("has_multiple_mirrors")) for badge in badges.values())
    full_ctx: dict[str, Any] = {
        "mirror_badges": badges,
        "any_multiple_mirrors": any_multiple,
        **context,
    }
    template_response = cast(Callable[..., Response], templates.TemplateResponse)
    return template_response(
        request=request,
        name=name,
        context=full_ctx,
        status_code=status_code,
    )


def render_error(request: Request, *, status_code: int, message: str) -> Response:
    """Render the shared error page with a clean status code and message."""
    return _render(
        request,
        "error.html",
        {
            "error": message,
            "status_code": status_code,
            "active_source": "all",
        },
        status_code=status_code,
    )


@web_router.get("/", response_class=HTMLResponse)
async def index(
    request: Request,
    scraper: ScraperDep,
    source: Annotated[str, Query(description="all | noodle | studentki | porno365")] = "all",
) -> Response:
    active_source = source if source in VALID_SEARCH_SOURCES else "all"
    try:
        home = await scraper.get_home_data()
    except Exception:
        logger.exception("Failed to load home page sections")
        home = {}

    return _render(
        request,
        "index.html",
        {
            "active_source": active_source,
            "categories": home.get("categories") or DEFAULT_CATEGORIES,
            "studentki_latest": (home.get("studentki_latest") or [])[:8],
            "porno365_latest": (home.get("porno365_latest") or [])[:8],
        },
    )


@web_router.get("/search", response_class=HTMLResponse)
async def search(
    request: Request,
    scraper: ScraperDep,
    q: Annotated[str | None, Query(max_length=200, description="Search query")] = None,
    page: Annotated[int, Query(ge=1, le=500, description="Page number")] = 1,
    source: Annotated[str, Query(description="all | noodle | studentki | porno365")] = "all",
) -> Response:
    active_source = source if source in VALID_SEARCH_SOURCES else "all"
    if not q or not q.strip():
        return await index(request, scraper=scraper, source=active_source)

    clean_q = q.strip()
    try:
        results = await scraper.search(clean_q, page=page, source=active_source)
    except Exception:
        logger.exception("Web search failed for source=%s page=%d", active_source, page)
        return render_error(
            request,
            status_code=502,
            message="Search is temporarily unavailable — please try again.",
        )

    return _render(
        request,
        "search_results.html",
        {
            "results": results,
            "query": clean_q,
            "page": page,
            "active_source": active_source,
        },
    )


@web_router.get("/browse", response_class=HTMLResponse)
async def browse(
    request: Request,
    scraper: ScraperDep,
    source: Annotated[str, Query(description="studentki | porno365")] = "studentki",
    path: Annotated[str, Query(max_length=200, description="Category/tag/model path")] = "/videos",
    f: Annotated[
        str | None,
        Query(max_length=200, description="Filter string (f for studentki, cc for porno365)"),
    ] = None,
    cc: Annotated[
        str | None,
        Query(max_length=200, description="Porno365 sub-category filter"),
    ] = None,
    page: Annotated[int, Query(ge=1, le=500)] = 1,
) -> Response:
    if not is_valid_browse_path(path):
        return render_error(request, status_code=400, message="Invalid browse path.")

    browse_source = "porno365" if source == "porno365" else "studentki"
    if browse_source == "porno365":
        effective_path = (
            "/" if path == "/videos" and request.query_params.get("path") is None else path
        )
        effective_filter = cc if cc is not None else f
    else:
        effective_path = path
        effective_filter = f

    try:
        data = await scraper.browse(
            browse_source,
            effective_path,
            f=effective_filter,
            page=page,
        )
    except Exception:
        logger.exception("Web browse failed for source=%s path=%s", browse_source, effective_path)
        return render_error(
            request,
            status_code=502,
            message="Failed to load category page — please try again.",
        )

    return _render(
        request,
        "browse.html",
        {
            "data": data,
            "browse_source": browse_source,
            "path": data.get("path", effective_path),
            "f": effective_filter or "",
            "page": page,
            "active_source": browse_source,
        },
    )


@web_router.get("/video/{source}/{video_id}", response_class=HTMLResponse)
async def video_detail_source(
    request: Request,
    source: str,
    video_id: str,
    scraper: ScraperDep,
) -> Response:
    if source not in VALID_VIDEO_SOURCES:
        return render_error(
            request,
            status_code=404,
            message=f"Unknown source '{source}'.",
        )
    if not is_valid_video_id(video_id):
        return render_error(request, status_code=400, message="Invalid video ID.")

    clean_id = video_id.strip()
    try:
        video = await scraper.get_video(source=source, video_id=clean_id)
    except Exception:
        logger.exception("Web video fetch failed for source=%s id=%s", source, clean_id)
        return render_error(
            request,
            status_code=502,
            message="Failed to load video — please try again.",
        )

    if not video:
        return render_error(
            request,
            status_code=404,
            message="Video not found. The link may be expired — try searching again.",
        )

    return _render(
        request,
        "video_detail.html",
        {"video": video, "active_source": source},
    )


@web_router.get("/video/{video_id}", response_class=HTMLResponse)
async def video_detail(
    request: Request,
    video_id: str,
    scraper: ScraperDep,
) -> Response:
    if not is_valid_video_id(video_id):
        return render_error(request, status_code=400, message="Invalid video ID.")

    clean_id = video_id.strip()
    try:
        video = await scraper.get_video_auto(clean_id)
    except Exception:
        logger.exception("Web auto video fetch failed for id=%s", clean_id)
        return render_error(
            request,
            status_code=502,
            message="Failed to load video — please try again.",
        )

    if not video:
        return render_error(
            request,
            status_code=404,
            message="Video not found. The link may be expired — try searching again.",
        )

    return _render(
        request,
        "video_detail.html",
        {"video": video, "active_source": video.get("source", "noodle")},
    )


@web_router.get("/mirrors", response_class=HTMLResponse)
async def mirrors_page(
    request: Request,
    scraper: ScraperDep,
) -> Response:
    try:
        status = await scraper.get_mirrors_status()
    except Exception:
        logger.exception("Failed to load mirrors status page")
        return render_error(
            request,
            status_code=502,
            message="Failed to load mirror status — please try again.",
        )

    return _render(
        request,
        "mirrors.html",
        {
            "studentki_snap": status["studentki"],
            "porno365_snap": status["porno365"],
            "noodle_ping": status["noodle"],
            "any_multiple_mirrors": bool(status.get("any_multiple_mirrors")),
            "active_source": "all",
        },
    )
