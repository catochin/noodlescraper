"""Async HTTP client with mirror failover and bounded versioned TTL cache."""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Hashable
from typing import Generic, Literal, TypeVar
from urllib.parse import urljoin

from curl_cffi import CurlOpt
from curl_cffi.requests import AsyncSession, Response
from curl_cffi.requests.errors import RequestsError

from noodlescraper.core.parsing import origin_of
from noodlescraper.models import MirrorProvider

logger = logging.getLogger(__name__)

T = TypeVar("T")

_CLOUDFLARE_MARKER = "Just a moment..."


class TTLCache(Generic[T]):
    """Bounded LRU + TTL cache keyed by arbitrary hashables and optional version."""

    def __init__(self, *, max_size: int = 256, ttl_seconds: float = 300.0) -> None:
        self._max_size = max(1, max_size)
        self._ttl_seconds = max(0.0, ttl_seconds)
        self._store: OrderedDict[Hashable, tuple[T, float, int]] = OrderedDict()

    def get(self, key: Hashable, *, version: int = 0) -> T | None:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires_at, entry_version = entry
        if entry_version != version or time.monotonic() >= expires_at:
            self._store.pop(key, None)
            return None
        self._store.move_to_end(key)
        return value

    def set(
        self,
        key: Hashable,
        value: T,
        *,
        version: int = 0,
        ttl: float | None = None,
    ) -> None:
        effective_ttl = self._ttl_seconds if ttl is None else max(0.0, ttl)
        expires_at = time.monotonic() + effective_ttl
        self._store[key] = (value, expires_at, version)
        self._store.move_to_end(key)
        while len(self._store) > self._max_size:
            self._store.popitem(last=False)

    def clear(self) -> None:
        self._store.clear()

    def __len__(self) -> int:
        return len(self._store)


class ScraperHttpClient:
    """Thin async HTTP wrapper over curl_cffi with mirror failover and Cloudflare detection."""

    def __init__(
        self,
        *,
        name: str = "scraper",
        mirror_provider: MirrorProvider | None = None,
        base_url: str | None = None,
        impersonate: str = "chrome",
        timeout: int = 15,
        max_clients: int = 30,
        verify_ssl: bool = True,
        cookies: dict[str, str] | None = None,
        max_attempts: int = 3,
    ) -> None:
        self.name = name
        self.mirror_provider = mirror_provider
        self.base_url = base_url.rstrip("/") if base_url else None
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.max_attempts = max(1, max_attempts)
        self.session = AsyncSession(
            impersonate=impersonate,
            timeout=timeout,
            max_clients=max_clients,
            verify=verify_ssl,
            cookies=cookies,
            curl_options={CurlOpt.IPRESOLVE: 1},
        )

    @property
    def active_origin(self) -> str:
        if self.mirror_provider is not None:
            return self.mirror_provider.active_origin
        return self.base_url or ""

    @property
    def origin_version(self) -> int:
        if self.mirror_provider is not None:
            return self.mirror_provider.origin_version
        return 0

    async def request(
        self,
        method: Literal["GET", "POST"],
        path_or_url: str,
        *,
        referer: str | None = None,
        data: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> Response | None:
        if self.mirror_provider is not None:
            await self.mirror_provider.ensure_ready()

        is_abs = path_or_url.startswith(("http://", "https://"))
        attempts = 1 if (is_abs or self.mirror_provider is None) else self.max_attempts
        tried: set[str] = set()
        req_timeout = timeout if timeout is not None else self.timeout

        for _ in range(attempts):
            origin = self.active_origin
            url = (
                path_or_url
                if is_abs
                else urljoin(origin.rstrip("/") + "/", path_or_url.lstrip("/"))
            )
            current_origin = origin_of(url)
            if not is_abs and current_origin in tried:
                break
            tried.add(current_origin)

            headers = self._build_headers(
                method=method,
                current_origin=current_origin,
                referer=referer,
                extra_headers=extra_headers,
            )

            try:
                if method == "POST":
                    resp = await self.session.post(
                        url,
                        data=data,
                        params=params,
                        headers=headers or None,
                        timeout=req_timeout,
                        allow_redirects=True,
                        verify=self.verify_ssl,
                    )
                else:
                    resp = await self.session.get(
                        url,
                        params=params,
                        headers=headers or None,
                        timeout=req_timeout,
                        allow_redirects=True,
                        verify=self.verify_ssl,
                    )

                body = resp.text or ""
                is_cf_challenge = _CLOUDFLARE_MARKER in body
                if resp.status_code == 200 and not is_cf_challenge:
                    return resp
                if resp.status_code in (403, 404) and not is_cf_challenge:
                    return resp

                logger.warning(
                    "[%s] %s %s returned HTTP %s (cf=%s)",
                    self.name,
                    method,
                    url,
                    resp.status_code,
                    is_cf_challenge,
                )
            except (RequestsError, TimeoutError, OSError) as exc:
                logger.warning("[%s] %s %s failed: %s", self.name, method, url, exc)

            if self.mirror_provider is None or is_abs:
                break
            nxt = self.mirror_provider.promote_next(current_origin)
            if not nxt:
                break

        return None

    async def get(
        self,
        path_or_url: str,
        *,
        referer: str | None = None,
        params: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> Response | None:
        return await self.request(
            "GET",
            path_or_url,
            referer=referer,
            params=params,
            extra_headers=extra_headers,
            timeout=timeout,
        )

    async def post(
        self,
        path_or_url: str,
        *,
        data: dict[str, str] | None = None,
        referer: str | None = None,
        params: dict[str, str] | None = None,
        extra_headers: dict[str, str] | None = None,
        timeout: int | None = None,
    ) -> Response | None:
        return await self.request(
            "POST",
            path_or_url,
            referer=referer,
            data=data,
            params=params,
            extra_headers=extra_headers,
            timeout=timeout,
        )

    async def close(self) -> None:
        await self.session.close()

    @staticmethod
    def _build_headers(
        *,
        method: Literal["GET", "POST"],
        current_origin: str,
        referer: str | None,
        extra_headers: dict[str, str] | None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {}
        if referer:
            headers["Referer"] = (
                referer
                if referer.startswith(("http://", "https://"))
                else urljoin(current_origin.rstrip("/") + "/", referer.lstrip("/"))
            )
        if method == "POST" and current_origin:
            headers["Origin"] = current_origin
        if extra_headers:
            headers.update(extra_headers)
        return headers
