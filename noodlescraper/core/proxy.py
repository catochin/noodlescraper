"""Hardened video stream proxy with SSRF protection, range validation, and single retry."""

from __future__ import annotations

import ipaddress
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from urllib.parse import urljoin, urlparse

from curl_cffi.requests import AsyncSession, Response
from curl_cffi.requests.errors import RequestsError
from fastapi import HTTPException, Request
from fastapi.responses import StreamingResponse

from noodlescraper.core.parsing import slugify

logger = logging.getLogger(__name__)

_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")
_BLOCKED_HOSTS = ("localhost", "localhost.localdomain")
_BLOCKED_SUFFIXES = (".localhost", ".local", ".internal")
_FORWARDED_RESPONSE_HEADERS = ("content-length", "content-range", "etag", "last-modified")
_RETRY_STATUS_CODES = (403, 404, 410)
_REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)
_CHUNK_SIZE = 65536


def validate_range_header(raw: str | None) -> str | None:
    """Validate an HTTP Range header against 'bytes=<start>-<end>'."""
    if not raw:
        return None
    cleaned = raw.strip()
    match = _RANGE_RE.match(cleaned)
    if not match:
        return None
    start, end = match.groups()
    if not start and not end:
        return None
    return cleaned


def is_safe_stream_url(url: str) -> bool:
    """Return True if url uses http(s) and does not target localhost or private/internal IPs."""
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() not in ("http", "https"):
        return False

    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    if host in _BLOCKED_HOSTS or host.endswith(_BLOCKED_SUFFIXES):
        return False

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return True

    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def safe_content_type(raw: str | None, download: bool) -> str:
    """Force safe media types so upstream cannot inject HTML/SVG responses."""
    if download:
        return "application/octet-stream"
    if not raw:
        return "application/octet-stream"
    media_type = raw.split(";", 1)[0].strip().lower()
    if media_type.startswith("video/") or media_type == "application/octet-stream":
        return media_type
    return "application/octet-stream"


async def _fetch_safe(
    session: AsyncSession,
    url: str,
    headers: dict[str, str],
    verify_ssl: bool,
    timeout: int,
    max_redirects: int = 5,
) -> Response:
    """Fetch a stream URL manually following redirects while validating SSRF on every hop."""
    current_url = url
    for hop in range(max_redirects + 1):
        if not is_safe_stream_url(current_url):
            if hop == 0:
                raise HTTPException(status_code=400, detail="Unsafe stream URL")
            raise HTTPException(status_code=502, detail="Unsafe redirect target")

        try:
            resp = await session.get(
                current_url,
                headers=headers,
                stream=True,
                allow_redirects=False,
                verify=verify_ssl,
                timeout=timeout,
            )
        except (RequestsError, TimeoutError, OSError) as exc:
            logger.warning("Upstream stream error for %s: %s", current_url, exc)
            raise HTTPException(status_code=502, detail="Upstream stream unavailable.") from exc

        if resp.status_code in _REDIRECT_STATUS_CODES:
            location = resp.headers.get("location")
            await resp.aclose()
            if not location:
                raise HTTPException(status_code=502, detail="Upstream stream unavailable.")
            next_url = urljoin(current_url, location.strip())
            if not is_safe_stream_url(next_url):
                raise HTTPException(status_code=502, detail="Unsafe redirect target")
            current_url = next_url
            continue

        return resp

    raise HTTPException(status_code=502, detail="Too many upstream redirects.")


async def proxy_video_stream(
    *,
    request: Request,
    session: AsyncSession,
    stream_url: str,
    referer_url: str,
    refresh_cb: Callable[[], Awaitable[tuple[str, str] | None]],
    filename_hint: str,
    download: bool = False,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> StreamingResponse:
    """Stream an upstream video with SSRF checks, Range support, and one refresh retry."""
    range_header = validate_range_header(request.headers.get("range"))

    def _build_headers(referer: str) -> dict[str, str]:
        fwd_headers: dict[str, str] = {"Referer": referer}
        if range_header is not None:
            fwd_headers["Range"] = range_header
        return fwd_headers

    upstream = await _fetch_safe(
        session=session,
        url=stream_url,
        headers=_build_headers(referer_url),
        verify_ssl=verify_ssl,
        timeout=timeout,
    )

    if upstream.status_code in _RETRY_STATUS_CODES:
        await upstream.aclose()
        refreshed = await refresh_cb()
        if refreshed is None:
            raise HTTPException(status_code=404, detail="Stream expired")
        upstream = await _fetch_safe(
            session=session,
            url=refreshed[0],
            headers=_build_headers(refreshed[1]),
            verify_ssl=verify_ssl,
            timeout=timeout,
        )

    if upstream.status_code not in (200, 206):
        status = upstream.status_code
        await upstream.aclose()
        raise HTTPException(status_code=502, detail=f"Upstream returned HTTP {status}")

    resp_headers: dict[str, str] = {
        "Accept-Ranges": upstream.headers.get("accept-ranges") or "bytes",
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
    }
    for header_name in _FORWARDED_RESPONSE_HEADERS:
        val = upstream.headers.get(header_name)
        if val:
            resp_headers[header_name.title()] = val

    content_type = safe_content_type(upstream.headers.get("content-type"), download=bool(download))
    if download:
        safe_name = slugify(filename_hint, default="video")
        resp_headers["Content-Disposition"] = f'attachment; filename="{safe_name}.mp4"'

    async def body_iter() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_content(chunk_size=_CHUNK_SIZE):
                if chunk:
                    yield chunk
        finally:
            await upstream.aclose()

    return StreamingResponse(
        body_iter(),
        status_code=upstream.status_code,
        headers=resp_headers,
        media_type=content_type,
    )
