"""Generic multi-mirror discovery, health probing, selection, and soft failover."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import socket
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import cast
from urllib.parse import parse_qs, unquote, urlparse

from curl_cffi import CurlHttpVersion, CurlOpt
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError
from selectolax.lexbor import LexborHTMLParser

from noodlescraper.core.parsing import normalize_origin, origin_of
from noodlescraper.models import MirrorEntry, MirrorSnapshot, SelectionMode

logger = logging.getLogger(__name__)

BING_URL = "https://www.bing.com/search"

HtmlValidator = Callable[[int, str], bool]
ApiValidator = Callable[[AsyncSession, str, str], Awaitable[tuple[bool, str | None]]]


class MirrorError(Exception):
    """Base exception for mirror selection and health operations."""


class MirrorNotFoundError(MirrorError):
    """Raised when a requested mirror URL or domain is not in the known mirror list."""


class MirrorUnavailableError(MirrorError):
    """Raised when a requested mirror exists but is currently offline or unverified."""


def _decode_bing_href(raw_href: str | None) -> str | None:
    if not raw_href:
        return None

    parsed = urlparse(raw_href)
    if parsed.path == "/ck/a" and (not parsed.netloc or parsed.netloc.lower().endswith("bing.com")):
        qs = parse_qs(parsed.query.lstrip("!"))
        u_val = qs.get("u", [None])[0]
        if not u_val:
            return None

        if u_val.startswith("a1"):
            b64 = u_val[2:]
            b64 += "=" * (-len(b64) % 4)
            try:
                raw_href = base64.urlsafe_b64decode(b64).decode("utf-8", errors="ignore")
            except (ValueError, UnicodeDecodeError):
                return None
        elif u_val.startswith(("http://", "https://")):
            raw_href = unquote(u_val)
        else:
            return None

        parsed = urlparse(raw_href)

    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None

    return raw_href


def _resolve_ipv4(host: str) -> str:
    addr = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
    return str(addr)


def _safe_normalize(url: str | None) -> str | None:
    if not url:
        return None
    try:
        return normalize_origin(url)
    except ValueError:
        return None


def _host_of(url: str) -> str:
    parsed = urlparse(url)
    return (parsed.hostname or "").lower().removeprefix("www.")


class MirrorManager:
    """Discovers, probes, ranks, pins, and fails over site mirrors without blocking requests."""

    def __init__(
        self,
        source_key: str,
        site_name: str,
        search_query: str,
        fallback_domains: list[str],
        cache_file: Path,
        validator: HtmlValidator,
        *,
        domain_needle: str | None = None,
        api_validator: ApiValidator | None = None,
        verify_ssl: bool = True,
        fallback_http: bool = False,
        bing_pages: int = 2,
        cache_ttl_seconds: int = 600,
        dead_retry_cooldown_seconds: float = 30.0,
        impersonate: str = "chrome",
    ) -> None:
        if not fallback_domains:
            raise ValueError("fallback_domains must contain at least one domain")

        self.source_key = source_key
        self.site_name = site_name
        self.search_query = search_query
        self.domain_needle = (domain_needle or search_query).lower()
        self.fallback_domains = list(fallback_domains)
        self.cache_file = Path(cache_file)
        self.validator = validator
        self.api_validator = api_validator
        self.verify_ssl = verify_ssl
        self.fallback_http = fallback_http
        self.bing_pages = bing_pages
        self.cache_ttl_seconds = cache_ttl_seconds
        self.dead_retry_cooldown_seconds = max(0.0, dead_retry_cooldown_seconds)
        self.impersonate = impersonate
        self._last_dead_retry: float = 0.0

        self.refresh_lock = asyncio.Lock()
        self._refresh_task: asyncio.Task[list[MirrorEntry]] | None = None

        self.mirrors: list[MirrorEntry] = []
        default_scheme = "https" if verify_ssl else "http"
        self.best_origin: str = f"{default_scheme}://{fallback_domains[0]}"
        self.selection_mode: SelectionMode = "auto"
        self.pinned_url: str | None = None
        self.failover_active: bool = False
        self.failover_reason: str | None = None
        self.origin_version: int = 0
        self.last_checked: float = 0.0
        self.discovery_source: str = "default"
        self.last_error: str | None = None

        self.hydrate_from_cache()

    @property
    def active_origin(self) -> str:
        return self.best_origin

    def hydrate_from_cache(self) -> bool:
        cached = self._load_cache()
        if not cached:
            return False

        raw_mode = cached.get("selection_mode")
        if raw_mode in ("auto", "manual"):
            self.selection_mode = cast(SelectionMode, raw_mode)
        raw_pinned = cached.get("pinned_url")
        self.pinned_url = _safe_normalize(raw_pinned) if isinstance(raw_pinned, str) else None
        if self.selection_mode == "manual" and self.pinned_url is None:
            self.selection_mode = "auto"

        mirrors = cached.get("mirrors")
        if isinstance(mirrors, list) and mirrors:
            self.mirrors = cast(
                list[MirrorEntry],
                [dict(m) for m in mirrors if isinstance(m, dict)],
            )
            raw_ts = cached.get("ts")
            self.last_checked = float(raw_ts) if isinstance(raw_ts, (int, float)) else 0.0
            self.discovery_source = str(cached.get("discovery_source") or "cache")
            raw_best = cached.get("best_origin")
            normalized_best = _safe_normalize(raw_best) if isinstance(raw_best, str) else None
            if normalized_best:
                self.best_origin = normalized_best
            self._recompute_active_origin()
            return True

        return False

    def _load_cache(self) -> dict[str, object] | None:
        if not self.cache_file.exists():
            return None
        try:
            data = json.loads(self.cache_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _save_cache(self) -> None:
        payload = {
            "ts": self.last_checked,
            "best_origin": self.best_origin,
            "selection_mode": self.selection_mode,
            "pinned_url": self.pinned_url,
            "discovery_source": self.discovery_source,
            "mirrors": self.mirrors,
        }
        tmp_path = self.cache_file.with_suffix(f"{self.cache_file.suffix}.tmp")
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp_path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp_path, self.cache_file)
        except OSError as exc:
            logger.warning("[%s] Failed to write mirror cache: %s", self.site_name, exc)
            with contextlib.suppress(OSError):
                if tmp_path.exists():
                    tmp_path.unlink()

    def _recompute_active_origin(self, reason: str | None = None) -> None:
        alive = [m for m in self.mirrors if m.get("alive") and m.get("origin")]
        fastest = str(alive[0]["origin"]) if alive else None

        if self.selection_mode == "manual" and self.pinned_url:
            pinned_entry = self._find_entry_by_origin(self.pinned_url)
            if pinned_entry is not None and pinned_entry.get("alive"):
                self.best_origin = str(pinned_entry["origin"])
                self.failover_active = False
                self.failover_reason = None
                return

            if fastest is not None:
                self.best_origin = fastest
                self.failover_active = True
                self.failover_reason = (
                    reason or f"Pinned mirror {self.pinned_url} is unavailable; using {fastest}"
                )
            else:
                self.failover_active = False
                self.failover_reason = reason or f"Pinned mirror {self.pinned_url} is unavailable"
            return

        self.failover_active = False
        self.failover_reason = None
        if fastest is not None:
            self.best_origin = fastest

    def _find_entry_by_origin(self, target_origin: str) -> MirrorEntry | None:
        norm_target = _safe_normalize(target_origin)
        if not norm_target:
            return None
        for entry in self.mirrors:
            if _safe_normalize(entry.get("origin")) == norm_target:
                return entry
        return None

    def _match_mirror(self, url: str) -> MirrorEntry | None:
        cleaned = url.strip()
        if not cleaned:
            return None

        if "://" in cleaned:
            try:
                norm_target = normalize_origin(cleaned)
            except ValueError:
                return None
            return self._find_entry_by_origin(norm_target)

        domain_target = cleaned.lower().rstrip("/").removeprefix("www.")
        for entry in self.mirrors:
            entry_domain = str(entry.get("domain") or "").lower().removeprefix("www.")
            origin_host = _host_of(str(entry.get("origin") or ""))
            if domain_target in (entry_domain, origin_host):
                return entry
        return None

    def select_mirror(self, url: str) -> MirrorSnapshot:
        """Pin a specific alive mirror by origin URL or domain."""
        matched = self._match_mirror(url)
        if matched is None:
            raise MirrorNotFoundError(f"Mirror not found for {self.site_name}: {url}")
        if not matched.get("alive"):
            raise MirrorUnavailableError(
                f"Mirror is currently unavailable for {self.site_name}: {matched['origin']}"
            )

        pinned = normalize_origin(str(matched["origin"]))
        self.selection_mode = "manual"
        self.pinned_url = pinned
        self.best_origin = str(matched["origin"])
        self.failover_active = False
        self.failover_reason = None
        self.origin_version += 1
        self._save_cache()
        return self.snapshot()

    def reset_to_auto(self) -> MirrorSnapshot:
        """Return to automatic fastest-mirror selection."""
        self.selection_mode = "auto"
        self.pinned_url = None
        self.failover_active = False
        self.failover_reason = None
        self._recompute_active_origin()
        self.origin_version += 1
        self._save_cache()
        return self.snapshot()

    def candidate_origins(self) -> list[str]:
        """Return deduplicated origins ordered with active_origin first, then remaining alive."""
        ordered: list[str] = []
        seen: set[str] = set()
        for candidate in [
            self.best_origin,
            *(str(m["origin"]) for m in self.mirrors if m.get("alive") and m.get("origin")),
        ]:
            norm = _safe_normalize(candidate) or candidate
            if norm and norm not in seen:
                seen.add(norm)
                ordered.append(candidate)
        return ordered

    def promote_next(self, failed_origin: str) -> str | None:
        """Mark failed_origin down and fail over to the next alive mirror if available."""
        norm_failed = _safe_normalize(failed_origin)
        for entry in self.mirrors:
            entry_norm = _safe_normalize(entry.get("origin"))
            if entry.get("origin") == failed_origin or (
                norm_failed is not None and entry_norm == norm_failed
            ):
                entry["alive"] = False
                entry["error"] = "Marked down after runtime failure"

        prev_best = self.best_origin
        self._recompute_active_origin(reason=f"Runtime failure on {failed_origin}")
        self.origin_version += 1

        next_entry = self._find_entry_by_origin(self.best_origin)
        if self.best_origin != prev_best and next_entry is not None and next_entry.get("alive"):
            self._save_cache()
            return self.best_origin
        return None

    def report_failure(self, origin: str) -> str | None:
        """Alias for promote_next() to satisfy MirrorProvider."""
        return self.promote_next(origin)

    async def discover_from_bing(self) -> list[str]:
        bing_ip = await asyncio.to_thread(_resolve_ipv4, "www.bing.com")
        cookies = {"SRCHHPGUSR": "ADLT=OFF"}

        domains: list[str] = []
        seen_domains: set[str] = set()

        async with AsyncSession(
            impersonate=self.impersonate,
            timeout=8,
            http_version=CurlHttpVersion.V2_0,
            curl_options={
                CurlOpt.IPRESOLVE: 1,
                CurlOpt.RESOLVE: [f"www.bing.com:443:{bing_ip}"],
            },
        ) as session:

            async def _fetch_page(page_idx: int) -> str | None:
                params = {
                    "q": self.search_query,
                    "form": "SAFESH",
                    "adlt": "off",
                }
                if page_idx > 0:
                    params["first"] = str(page_idx * 10 + 1)

                resp = await asyncio.wait_for(
                    session.get(
                        BING_URL,
                        params=params,
                        cookies=cookies,
                        allow_redirects=True,
                    ),
                    timeout=9,
                )
                return resp.text

            pages_html = await asyncio.gather(
                *(_fetch_page(i) for i in range(self.bing_pages)),
                return_exceptions=True,
            )

            for item in pages_html:
                if isinstance(item, asyncio.CancelledError):
                    raise item
                if isinstance(item, BaseException) or not item:
                    continue

                tree = LexborHTMLParser(item)
                links = tree.css("li.b_algo a[href]") or tree.css("#b_results h2 a[href]")
                for node in links:
                    clean_url = _decode_bing_href(node.attributes.get("href"))
                    if not clean_url:
                        continue
                    domain = _host_of(clean_url)
                    if not domain or self.domain_needle not in domain:
                        continue
                    if domain not in seen_domains:
                        seen_domains.add(domain)
                        domains.append(domain)

        return domains

    async def _discover_domains(self) -> tuple[list[str], str]:
        candidates: list[str] = []
        self.last_error = None
        source_used = "fallback"

        try:
            candidates = await self.discover_from_bing()
            if candidates:
                source_used = "bing"
        except (RequestsError, TimeoutError, OSError, ValueError) as exc:
            logger.warning("[%s] Bing discovery failed: %s", self.site_name, exc)
            self.last_error = "Mirror discovery failed"

        if not candidates:
            cached = self._load_cache()
            cached_mirrors = cached.get("mirrors") if cached else None
            if isinstance(cached_mirrors, list) and cached_mirrors:
                candidates = [
                    str(m["domain"])
                    for m in cached_mirrors
                    if isinstance(m, dict) and m.get("domain")
                ]
                source_used = "cache"

        if not candidates:
            candidates = list(self.fallback_domains)
            source_used = "fallback"

        for fb in self.fallback_domains:
            if fb not in candidates:
                candidates.append(fb)

        if self.pinned_url:
            pinned_host = _host_of(self.pinned_url)
            if pinned_host and pinned_host not in candidates:
                candidates.append(pinned_host)

        return candidates, source_used

    async def _probe_single_domain(
        self,
        session: AsyncSession,
        sem: asyncio.Semaphore,
        domain: str,
    ) -> tuple[MirrorEntry, str]:
        schemes: tuple[str, ...] = ("https", "http") if self.fallback_http else ("https",)
        async with sem:
            result: tuple[MirrorEntry, str] | None = None
            for scheme in schemes:
                url = f"{scheme}://{domain}/"
                t0 = time.perf_counter()
                try:
                    resp = await asyncio.wait_for(
                        session.get(
                            url,
                            allow_redirects=True,
                            verify=self.verify_ssl,
                            timeout=3.5,
                        ),
                        timeout=4.5,
                    )
                    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                    html = resp.text or ""
                    is_real = self.validator(resp.status_code, html)
                    final_origin = origin_of(str(resp.url)) if resp.url else url.rstrip("/")
                    result = (
                        MirrorEntry(
                            domain=domain,
                            origin=final_origin,
                            alive=is_real,
                            api_verified=False,
                            status=resp.status_code,
                            latency_ms=elapsed_ms,
                            error=None if is_real else f"Unexpected HTTP {resp.status_code}",
                        ),
                        html if is_real else "",
                    )
                    if is_real:
                        return result
                except (RequestsError, TimeoutError, OSError, ValueError) as exc:
                    elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
                    logger.debug("[%s] Probe failed for %s: %s", self.site_name, url, exc)
                    err_label = (
                        "Request timed out" if isinstance(exc, TimeoutError) else "Connection error"
                    )
                    result = (
                        MirrorEntry(
                            domain=domain,
                            origin=url.rstrip("/"),
                            alive=False,
                            api_verified=False,
                            status=None,
                            latency_ms=elapsed_ms,
                            error=err_label,
                        ),
                        "",
                    )

            assert result is not None
            return result

    async def _probe_domains(
        self,
        session: AsyncSession,
        domains: list[str],
    ) -> dict[str, tuple[MirrorEntry, str]]:
        sem = asyncio.Semaphore(12)
        probe_raw = await asyncio.gather(
            *(self._probe_single_domain(session, sem, domain) for domain in domains)
        )

        by_origin: dict[str, tuple[MirrorEntry, str]] = {}
        for item, html in probe_raw:
            key = item["origin"] if item["alive"] else f"dead:{item['domain']}"
            existing = by_origin.get(key)
            if existing is None or (
                item["alive"] and item["latency_ms"] < existing[0]["latency_ms"]
            ):
                by_origin[key] = (item, html)
        return by_origin

    async def _verify_api_origins(
        self,
        session: AsyncSession,
        by_origin: dict[str, tuple[MirrorEntry, str]],
    ) -> list[MirrorEntry]:
        if self.api_validator is None:
            return [entry[0] for entry in by_origin.values()]

        api_sem = asyncio.Semaphore(6)
        api_validator = self.api_validator

        async def _run_api_check(entry: tuple[MirrorEntry, str]) -> MirrorEntry:
            item, html = entry
            if not item["alive"]:
                return item
            async with api_sem:
                try:
                    ok, err_msg = await asyncio.wait_for(
                        api_validator(session, item["origin"], html),
                        timeout=7,
                    )
                except (RequestsError, TimeoutError, OSError, ValueError) as exc:
                    logger.debug(
                        "[%s] API check error for %s: %s",
                        self.site_name,
                        item["origin"],
                        exc,
                    )
                    ok, err_msg = False, "API check failed"
            item["api_verified"] = ok
            if not ok:
                item["alive"] = False
                item["error"] = err_msg or "API check failed"
            return item

        return list(await asyncio.gather(*(_run_api_check(entry) for entry in by_origin.values())))

    @staticmethod
    def _rank_mirrors(items: list[MirrorEntry]) -> list[MirrorEntry]:
        return sorted(items, key=lambda m: (not m["alive"], m["latency_ms"]))

    async def refresh(self, force: bool = False) -> list[MirrorEntry]:
        async with self.refresh_lock:
            now = time.time()
            if (
                not force
                and self.mirrors
                and self.last_checked > 0
                and (now - self.last_checked) < self.cache_ttl_seconds
            ):
                return self.mirrors

            candidates, source_used = await self._discover_domains()

            async with AsyncSession(
                impersonate=self.impersonate,
                timeout=4,
                verify=self.verify_ssl,
                curl_options={CurlOpt.IPRESOLVE: 1},
            ) as probe_session:
                by_origin = await self._probe_domains(probe_session, candidates)
                verified = await self._verify_api_origins(probe_session, by_origin)

            prev_best = self.best_origin
            self.mirrors = self._rank_mirrors(verified)
            self.discovery_source = source_used
            self.last_checked = time.time()
            self._recompute_active_origin()
            if self.best_origin != prev_best:
                self.origin_version += 1

            self._save_cache()
            return self.mirrors

    def _on_refresh_done(self, task: asyncio.Task[list[MirrorEntry]]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("[%s] Background mirror refresh failed: %s", self.site_name, exc)

    def trigger_refresh(self, force: bool = False) -> asyncio.Task[list[MirrorEntry]]:
        if self._refresh_task is not None and not self._refresh_task.done():
            return self._refresh_task
        task = asyncio.create_task(self.refresh(force=force))
        task.add_done_callback(self._on_refresh_done)
        self._refresh_task = task
        return task

    async def ensure_ready(self) -> str:
        now = time.time()
        has_alive = any(m.get("alive") for m in self.mirrors)

        if self.mirrors and has_alive:
            if (now - self.last_checked) >= self.cache_ttl_seconds:
                self.trigger_refresh(force=False)
            return self.best_origin

        if not self.mirrors:
            task = self.trigger_refresh(force=True)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=5.0)
            return self.best_origin

        # All known mirrors are dead: retry with a bounded cooldown instead of waiting full TTL.
        mono_now = time.monotonic()
        if (
            self._last_dead_retry == 0.0
            or (mono_now - self._last_dead_retry) >= self.dead_retry_cooldown_seconds
        ):
            self._last_dead_retry = mono_now
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self.refresh(force=True), timeout=5.0)
        return self.best_origin

    def is_refreshing(self) -> bool:
        return self._refresh_task is not None and not self._refresh_task.done()

    def snapshot(self) -> MirrorSnapshot:
        alive_mirrors = [m for m in self.mirrors if m.get("alive")]
        fastest_origin = str(alive_mirrors[0]["origin"]) if alive_mirrors else None
        norm_active = _safe_normalize(self.best_origin)
        norm_pinned = _safe_normalize(self.pinned_url)
        norm_fastest = _safe_normalize(fastest_origin)

        copied_mirrors: list[MirrorEntry] = []
        for entry in self.mirrors:
            norm_entry = _safe_normalize(entry.get("origin"))
            copied: MirrorEntry = cast(MirrorEntry, dict(entry))
            copied["is_selected"] = bool(
                self.selection_mode == "manual"
                and norm_pinned is not None
                and norm_entry == norm_pinned
            )
            copied["is_active"] = bool(norm_active is not None and norm_entry == norm_active)
            copied["is_fastest"] = bool(norm_fastest is not None and norm_entry == norm_fastest)
            copied_mirrors.append(copied)

        alive_count = len(alive_mirrors)
        return MirrorSnapshot(
            source=self.source_key,
            site=self.site_name,
            best_origin=self.best_origin,
            active_url=self.best_origin,
            selection_mode=self.selection_mode,
            selected_url=self.pinned_url,
            failover_active=self.failover_active,
            failover_reason=self.failover_reason,
            has_multiple_mirrors=alive_count > 1,
            selectable_count=alive_count,
            discovery_source=self.discovery_source,
            last_checked=self.last_checked,
            last_error=self.last_error,
            refreshing=self.is_refreshing(),
            alive_count=alive_count,
            total_count=len(self.mirrors),
            mirrors=copied_mirrors,
        )

    async def close(self) -> None:
        if self._refresh_task is not None and not self._refresh_task.done():
            self._refresh_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._refresh_task
