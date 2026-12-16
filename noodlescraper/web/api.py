"""JSON API and proxied video stream routes for NoodleScraper."""

from __future__ import annotations

import logging
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from noodlescraper.core.mirrors import MirrorNotFoundError, MirrorUnavailableError
from noodlescraper.core.proxy import proxy_video_stream
from noodlescraper.models import SourceName
from noodlescraper.scrapers.unified import UnifiedScraper

logger = logging.getLogger(__name__)

api_router = APIRouter()

SearchSource = Literal["all", "noodle", "studentki", "porno365"]
BrowseSource = Literal["studentki", "porno365"]
MirrorSource = Literal["studentki", "porno365"]

VALID_SEARCH_SOURCES: tuple[SearchSource, ...] = ("all", "noodle", "studentki", "porno365")
VALID_VIDEO_SOURCES: tuple[SourceName, ...] = ("noodle", "studentki", "porno365")
VALID_BROWSE_SOURCES: tuple[BrowseSource, ...] = ("studentki", "porno365")
VALID_MIRROR_SOURCES: tuple[MirrorSource, ...] = ("studentki", "porno365")

_VIDEO_ID_RE = re.compile(r"^[A-Za-z0-9_.\-/]{1,128}$")


class SelectMirrorRequest(BaseModel):
    source: str = Field(..., min_length=1, max_length=32)
    url: str = Field(..., min_length=1, max_length=256)


class AutoMirrorRequest(BaseModel):
    source: str = Field(..., min_length=1, max_length=32)


def get_scraper(request: Request) -> UnifiedScraper:
    """Resolve the lifespan-managed UnifiedScraper from FastAPI application state."""
    scraper: UnifiedScraper | None = getattr(request.app.state, "scraper", None)
    if scraper is None:
        raise HTTPException(status_code=503, detail="Scraper service is not initialized")
    return scraper


ScraperDep = Annotated[UnifiedScraper, Depends(get_scraper)]


def is_valid_video_id(video_id: str) -> bool:
    """Check whether video_id matches the safe identifier pattern without path traversal."""
    cleaned = video_id.strip()
    return bool(cleaned) and ".." not in cleaned and bool(_VIDEO_ID_RE.fullmatch(cleaned))


def validate_video_id(video_id: str) -> str:
    """Validate and return a trimmed video ID, raising HTTP 400 if invalid."""
    cleaned = video_id.strip()
    if not is_valid_video_id(cleaned):
        raise HTTPException(status_code=400, detail="Invalid video ID")
    return cleaned


def is_valid_browse_path(path: str) -> bool:
    """Validate a site-relative browse path (leading slash, no '..', <= 200 chars)."""
    if not path or len(path) > 200:
        return False
    if not path.startswith("/") or ".." in path:
        return False
    return not any(ord(ch) < 32 for ch in path)


def validate_browse_path(path: str) -> str:
    """Validate a browse path, raising HTTP 400 if invalid."""
    if not is_valid_browse_path(path):
        raise HTTPException(status_code=400, detail="Invalid browse path")
    return path


async def _stream_video(
    request: Request,
    scraper: UnifiedScraper,
    source: BrowseSource,
    video_id: str,
    quality_index: int = 0,
    download: int = 0,
) -> StreamingResponse:
    """Resolve an upstream stream URL via UnifiedScraper and proxy it safely."""
    clean_id = validate_video_id(video_id)
    resolved = await scraper.resolve_stream(
        source,
        clean_id,
        quality_index=quality_index,
        force_refresh=False,
    )
    if resolved is None:
        raise HTTPException(status_code=404, detail="Stream not found")

    stream_url, referer_url, title, session, verify_ssl = resolved

    async def _refresh() -> tuple[str, str] | None:
        refreshed = await scraper.resolve_stream(
            source,
            clean_id,
            quality_index=quality_index,
            force_refresh=True,
        )
        if refreshed is None:
            return None
        return refreshed[0], refreshed[1]

    stream_timeout = int(getattr(getattr(scraper, "settings", None), "stream_timeout", 30))
    return await proxy_video_stream(
        request=request,
        session=session,
        stream_url=stream_url,
        referer_url=referer_url,
        refresh_cb=_refresh,
        filename_hint=title or f"{source}_{clean_id}",
        download=bool(download),
        verify_ssl=verify_ssl,
        timeout=stream_timeout,
    )


@api_router.get("/api/search")
async def api_search(
    scraper: ScraperDep,
    q: Annotated[str | None, Query(max_length=200, description="Search query")] = None,
    page: Annotated[int, Query(ge=1, le=500, description="Page number")] = 1,
    source: Annotated[
        SearchSource,
        Query(description="all | noodle | studentki | porno365"),
    ] = "all",
    with_sources: Annotated[
        bool,
        Query(description="Merge direct links into NoodleMagazine results"),
    ] = False,
) -> JSONResponse:
    if not q or not q.strip():
        raise HTTPException(status_code=400, detail="No search query provided")
    try:
        result = await scraper.search(
            q.strip(),
            page=page,
            source=source,
            with_sources=with_sources,
        )
    except Exception as exc:
        logger.exception("API search failed for source=%s page=%d", source, page)
        raise HTTPException(status_code=502, detail="Search failed. Please try again.") from exc
    return JSONResponse(content=result)


@api_router.get("/api/browse")
async def api_browse(
    scraper: ScraperDep,
    source: Annotated[BrowseSource, Query(description="studentki | porno365")] = "studentki",
    path: Annotated[str, Query(max_length=200, description="Category/tag/model path")] = "/videos",
    f: Annotated[str | None, Query(max_length=200)] = None,
    cc: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=1, le=500)] = 1,
) -> JSONResponse:
    clean_path = validate_browse_path(path)
    effective_filter = (
        cc if (source == "porno365" and cc is not None) else (f if f is not None else cc)
    )
    try:
        data = await scraper.browse(source, clean_path, f=effective_filter, page=page)
    except Exception as exc:
        logger.exception("API browse failed for source=%s path=%s", source, clean_path)
        raise HTTPException(
            status_code=502,
            detail="Failed to load browse results. Please try again.",
        ) from exc
    return JSONResponse(content=data)


@api_router.get("/api/video/{source}/{video_id}")
async def api_video_source(
    source: str,
    video_id: str,
    scraper: ScraperDep,
) -> JSONResponse:
    if source not in VALID_VIDEO_SOURCES:
        raise HTTPException(status_code=400, detail="Invalid source")
    clean_id = validate_video_id(video_id)
    try:
        video = await scraper.get_video(source=source, video_id=clean_id)
    except Exception as exc:
        logger.exception("API video fetch failed for source=%s id=%s", source, clean_id)
        raise HTTPException(
            status_code=502,
            detail="Failed to load video details. Please try again.",
        ) from exc
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return JSONResponse(content=video)


@api_router.get("/api/video/{video_id}")
async def api_video(
    video_id: str,
    scraper: ScraperDep,
) -> JSONResponse:
    clean_id = validate_video_id(video_id)
    try:
        video = await scraper.get_video_auto(clean_id)
    except Exception as exc:
        logger.exception("API auto video fetch failed for id=%s", clean_id)
        raise HTTPException(
            status_code=502,
            detail="Failed to load video details. Please try again.",
        ) from exc
    if not video:
        raise HTTPException(status_code=404, detail="Video not found")
    return JSONResponse(content=video)


@api_router.get("/api/mirrors")
async def api_mirrors(scraper: ScraperDep) -> JSONResponse:
    try:
        status = await scraper.get_mirrors_status()
    except Exception as exc:
        logger.exception("Failed to fetch mirror status")
        raise HTTPException(
            status_code=502,
            detail="Failed to retrieve mirror status.",
        ) from exc
    return JSONResponse(content=status)


@api_router.post("/api/mirrors/refresh")
async def api_mirrors_refresh(scraper: ScraperDep) -> JSONResponse:
    try:
        snapshots = await scraper.refresh_mirrors(force=True)
    except Exception as exc:
        logger.exception("Failed to refresh mirrors")
        raise HTTPException(
            status_code=502,
            detail="Failed to refresh mirrors.",
        ) from exc
    studentki_snap = snapshots["studentki"]
    porno365_snap = snapshots["porno365"]
    any_multiple = bool(
        studentki_snap.get("has_multiple_mirrors") or porno365_snap.get("has_multiple_mirrors")
    )
    return JSONResponse(
        content={
            "studentki": studentki_snap,
            "porno365": porno365_snap,
            "any_multiple_mirrors": any_multiple,
        }
    )


@api_router.post("/api/mirrors/select")
async def api_mirrors_select(
    payload: SelectMirrorRequest,
    scraper: ScraperDep,
) -> JSONResponse:
    if payload.source not in VALID_MIRROR_SOURCES:
        raise HTTPException(
            status_code=400,
            detail="Mirror selection is only supported for 'studentki' and 'porno365'",
        )
    try:
        snap = scraper.select_mirror(payload.source, payload.url)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid mirror source or URL") from exc
    except MirrorNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Mirror not found") from exc
    except MirrorUnavailableError as exc:
        raise HTTPException(status_code=409, detail="Mirror is currently unavailable") from exc
    return JSONResponse(content={"ok": True, "source": payload.source, "snapshot": snap})


@api_router.post("/api/mirrors/auto")
async def api_mirrors_auto(
    payload: AutoMirrorRequest,
    scraper: ScraperDep,
) -> JSONResponse:
    if payload.source not in VALID_MIRROR_SOURCES:
        raise HTTPException(
            status_code=400,
            detail="Mirror selection is only supported for 'studentki' and 'porno365'",
        )
    try:
        snap = scraper.reset_mirror_to_auto(payload.source)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid mirror source") from exc
    return JSONResponse(content={"ok": True, "source": payload.source, "snapshot": snap})


@api_router.get("/stream/studentki/{video_id}")
async def stream_studentki(
    request: Request,
    video_id: str,
    scraper: ScraperDep,
    download: Annotated[int, Query(ge=0, le=1)] = 0,
) -> StreamingResponse:
    return await _stream_video(
        request=request,
        scraper=scraper,
        source="studentki",
        video_id=video_id,
        quality_index=0,
        download=download,
    )


@api_router.get("/stream/porno365/{video_id}")
async def stream_porno365(
    request: Request,
    video_id: str,
    scraper: ScraperDep,
    q: Annotated[int, Query(ge=0, le=20)] = 0,
    download: Annotated[int, Query(ge=0, le=1)] = 0,
) -> StreamingResponse:
    return await _stream_video(
        request=request,
        scraper=scraper,
        source="porno365",
        video_id=video_id,
        quality_index=q,
        download=download,
    )


@api_router.get("/stream/{source}/{video_id}")
async def stream_source(
    request: Request,
    source: str,
    video_id: str,
    scraper: ScraperDep,
    q: Annotated[int, Query(ge=0, le=20)] = 0,
    download: Annotated[int, Query(ge=0, le=1)] = 0,
) -> StreamingResponse:
    if source == "studentki":
        return await _stream_video(
            request=request,
            scraper=scraper,
            source="studentki",
            video_id=video_id,
            quality_index=q,
            download=download,
        )
    if source == "porno365":
        return await _stream_video(
            request=request,
            scraper=scraper,
            source="porno365",
            video_id=video_id,
            quality_index=q,
            download=download,
        )
    raise HTTPException(status_code=400, detail="Unsupported stream source")


@api_router.get("/health")
async def health_check(scraper: ScraperDep) -> dict[str, object]:
    return {
        "status": "ok",
        "sources": ["noodle", "studentki", "porno365"],
        "mirrors": scraper.get_mirror_badges(),
    }
