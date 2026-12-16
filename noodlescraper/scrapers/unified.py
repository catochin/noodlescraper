"""Unified facade coordinating NoodleMagazine, Sex-Studentki, Porno365, and mirror managers."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable
from functools import partial
from typing import Any

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError

from noodlescraper.config import Settings, load_settings
from noodlescraper.core.mirrors import MirrorManager
from noodlescraper.models import (
    BrowseResult,
    MirrorBadge,
    MirrorSnapshot,
    ProfileCard,
    SearchResult,
    VideoCard,
    VideoDetail,
)
from noodlescraper.scrapers.noodle import NoodleScraper
from noodlescraper.scrapers.porno365 import Porno365Scraper, is_valid_porno365, test_porno365_origin
from noodlescraper.scrapers.studentki import (
    DEFAULT_CATEGORIES,
    SexStudentkiScraper,
    is_valid_studentki,
    test_studentki_origin,
)

logger = logging.getLogger(__name__)

VALID_SOURCES: tuple[str, ...] = ("all", "noodle", "studentki", "porno365")


class UnifiedScraper:
    """Coordinates all three scrapers, mirror selection/health, and stream resolution."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or load_settings()

        self.studentki_mirrors = MirrorManager(
            source_key="studentki",
            site_name="Sex-Studentki",
            search_query="sex-studentki",
            domain_needle="sex-studentki",
            fallback_domains=["ru.sex-studentki.guru", "sex-studentki.guru"],
            cache_file=self.settings.cache_dir / ".mirror_cache.json",
            validator=is_valid_studentki,
            api_validator=test_studentki_origin,
            verify_ssl=True,
            fallback_http=False,
            cache_ttl_seconds=self.settings.mirror_cache_ttl,
        )
        self.porno365_mirrors = MirrorManager(
            source_key="porno365",
            site_name="Porno365",
            search_query="porno365",
            domain_needle="porno365",
            fallback_domains=["porno365.plus", "7porno365.fun"],
            cache_file=self.settings.cache_dir / ".porno365_mirror_cache.json",
            validator=is_valid_porno365,
            api_validator=partial(
                test_porno365_origin, verify_ssl=self.settings.porno365_verify_ssl
            ),
            verify_ssl=self.settings.porno365_verify_ssl,
            fallback_http=True,
            cache_ttl_seconds=self.settings.mirror_cache_ttl,
        )
        self._mirror_managers: dict[str, MirrorManager] = {
            "studentki": self.studentki_mirrors,
            "porno365": self.porno365_mirrors,
        }

        self.noodle = NoodleScraper(timeout=self.settings.http_timeout)
        self.studentki = SexStudentkiScraper(
            self.studentki_mirrors,
            timeout=self.settings.http_timeout,
        )
        self.porno365 = Porno365Scraper(
            self.porno365_mirrors,
            timeout=self.settings.http_timeout,
            verify_ssl=self.settings.porno365_verify_ssl,
        )
        self._startup_task: asyncio.Task[None] | None = None

    async def _background_startup(self) -> None:
        await self.refresh_mirrors(force=True)

        for mgr in self._mirror_managers.values():
            alive = [m for m in mgr.mirrors if m.get("alive")]
            logger.info(
                "[%s] Discovery=%s | Alive=%d/%d | Best=%s",
                mgr.site_name,
                mgr.discovery_source,
                len(alive),
                len(mgr.mirrors),
                mgr.best_origin,
            )
            for mirror in mgr.mirrors:
                state = "OK (API)" if mirror["alive"] else f"DEAD ({mirror.get('error')})"
                logger.debug(
                    "  - %s -> %s [%s ms] %s",
                    mirror["domain"],
                    mirror["origin"],
                    mirror["latency_ms"],
                    state,
                )

        async def _warm(coro: Awaitable[Any], label: str) -> None:
            try:
                await coro
            except (RequestsError, TimeoutError, OSError, ValueError) as exc:
                logger.warning("%s homepage warmup skipped: %s", label, exc)

        await asyncio.gather(
            _warm(self.studentki.get_home_sections(use_cache=False), "Studentki"),
            _warm(self.porno365.get_home_sections(use_cache=False), "Porno365"),
        )

    def start_background_refresh(self) -> None:
        """Schedule non-blocking startup mirror discovery and homepage warmup."""
        logger.info(
            "Fast boot | Studentki=%s | Porno365=%s (refreshing mirrors in background)",
            self.studentki_mirrors.best_origin,
            self.porno365_mirrors.best_origin,
        )
        if self._startup_task is None or self._startup_task.done():
            task = asyncio.create_task(self._background_startup())
            task.add_done_callback(self._on_startup_done)
            self._startup_task = task

    @staticmethod
    def _on_startup_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.warning("Background startup refresh failed: %s", exc)

    async def close(self) -> None:
        """Cancel background tasks and close all mirror managers and HTTP sessions."""
        if self._startup_task is not None and not self._startup_task.done():
            self._startup_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._startup_task

        await asyncio.gather(
            self.studentki_mirrors.close(),
            self.porno365_mirrors.close(),
            self.noodle.close(),
            self.studentki.close(),
            self.porno365.close(),
            return_exceptions=True,
        )

    def invalidate_source_caches(self, source: str) -> None:
        """Clear per-scraper caches for a given mirror-backed source."""
        if source == "studentki":
            self.studentki.invalidate_caches()
        elif source == "porno365":
            self.porno365.invalidate_caches()

    def _require_mirror_manager(self, source: str) -> MirrorManager:
        mgr = self._mirror_managers.get(source)
        if mgr is None:
            raise ValueError(f"Unsupported mirror source: {source!r}")
        return mgr

    def select_mirror(self, source: str, url: str) -> MirrorSnapshot:
        """Pin a specific alive mirror for a source and invalidate its caches."""
        mgr = self._require_mirror_manager(source)
        snap = mgr.select_mirror(url)
        self.invalidate_source_caches(source)
        return snap

    def reset_mirror_to_auto(self, source: str) -> MirrorSnapshot:
        """Reset a source to automatic fastest-mirror selection and invalidate its caches."""
        mgr = self._require_mirror_manager(source)
        snap = mgr.reset_to_auto()
        self.invalidate_source_caches(source)
        return snap

    async def refresh_mirrors(self, force: bool = True) -> dict[str, MirrorSnapshot]:
        """Refresh mirror discovery and health checks for all mirror-backed sources."""
        await asyncio.gather(
            self.studentki_mirrors.refresh(force=force),
            self.porno365_mirrors.refresh(force=force),
        )
        return {
            "studentki": self.studentki_mirrors.snapshot(),
            "porno365": self.porno365_mirrors.snapshot(),
        }

    async def get_mirrors_status(self) -> dict[str, Any]:
        """Return full mirror snapshots for all sources plus a live NoodleMagazine ping."""
        studentki_snap = self.studentki_mirrors.snapshot()
        porno365_snap = self.porno365_mirrors.snapshot()
        noodle_ping = await self.noodle.ping()
        return {
            "any_multiple_mirrors": bool(
                studentki_snap["has_multiple_mirrors"] or porno365_snap["has_multiple_mirrors"]
            ),
            "studentki": studentki_snap,
            "porno365": porno365_snap,
            "noodle": noodle_ping,
        }

    def get_mirror_badges(self) -> dict[str, MirrorBadge]:
        """Build compact mirror badge payloads for header/template controls."""
        return {
            source: self._badge_from_snapshot(mgr.snapshot())
            for source, mgr in self._mirror_managers.items()
        }

    @staticmethod
    def _badge_from_snapshot(snap: MirrorSnapshot) -> MirrorBadge:
        active_url = snap["active_url"]
        domain = active_url.replace("https://", "").replace("http://", "")
        best_latency: float | None = None
        for mirror in snap["mirrors"]:
            if mirror.get("origin") == active_url and mirror.get("alive"):
                best_latency = mirror.get("latency_ms")
                break
        return MirrorBadge(
            source=snap["source"],
            site=snap["site"],
            domain=domain,
            active_url=active_url,
            latency_ms=best_latency,
            alive=snap["alive_count"],
            total=snap["total_count"],
            selection_mode=snap["selection_mode"],
            selected_url=snap["selected_url"],
            failover_active=snap["failover_active"],
            has_multiple_mirrors=snap["has_multiple_mirrors"],
            mirrors=snap["mirrors"],
        )

    @staticmethod
    def _unpack_result(
        res: SearchResult | BaseException,
        name: str,
        errors: dict[str, str],
    ) -> tuple[list[VideoCard], list[ProfileCard], bool, int | None]:
        if isinstance(res, asyncio.CancelledError):
            raise res
        if isinstance(res, BaseException):
            logger.warning("[%s] Source request failed: %s", name, res)
            errors[name] = "Source request failed"
            return [], [], False, None
        if res.get("error"):
            errors[name] = str(res["error"])
            return [], [], False, None
        raw_max_page = res.get("max_page")
        max_page = int(raw_max_page) if isinstance(raw_max_page, int) else None
        return (
            list(res.get("videos") or []),
            list(res.get("profiles") or []),
            bool(res.get("has_next")),
            max_page,
        )

    @staticmethod
    def _build_search_envelope(
        *,
        source: str,
        query: str,
        page: int,
        videos: list[VideoCard],
        profiles: list[ProfileCard],
        counts: dict[str, int],
        errors: dict[str, str],
        error: str | None,
        has_next: bool,
        max_page: int | None = None,
    ) -> dict[str, Any]:
        resolved_max_page = max_page
        if resolved_max_page is None and source == "porno365":
            resolved_max_page = page + 1 if has_next else page
        return {
            "source": source,
            "query": query,
            "page": page,
            "videos": videos,
            "profiles": profiles,
            "counts": counts,
            "errors": errors,
            "error": error,
            "has_next": has_next,
            "max_page": resolved_max_page,
        }

    async def search(
        self,
        query: str,
        page: int = 1,
        source: str = "all",
        with_sources: bool = False,
    ) -> dict[str, Any]:
        """Search one or all video sources using unified 1-indexed pagination."""
        src = source if source in VALID_SOURCES else "all"

        if src != "all":
            if src == "noodle":
                res = await self.noodle.search_videos(query, page=page, with_sources=with_sources)
            elif src == "studentki":
                res = await self.studentki.search_videos(query, page=page)
            else:
                res = await self.porno365.search_videos(query, page=page)

            errors: dict[str, str] = {}
            videos, profiles, has_next, max_page = self._unpack_result(res, src, errors)
            counts = {"noodle": 0, "studentki": 0, "porno365": 0}
            counts[src] = len(videos)
            return self._build_search_envelope(
                source=src,
                query=query,
                page=page,
                videos=videos,
                profiles=profiles,
                counts=counts,
                errors=errors,
                error=errors.get(src),
                has_next=has_next,
                max_page=max_page,
            )

        n_res, s_res, p_res = await asyncio.gather(
            self.noodle.search_videos(query, page=page, with_sources=with_sources),
            self.studentki.search_videos(query, page=page),
            self.porno365.search_videos(query, page=page),
            return_exceptions=True,
        )

        errors = {}
        n_videos, _, n_next, n_max = self._unpack_result(n_res, "noodle", errors)
        s_videos, s_profiles, s_next, s_max = self._unpack_result(s_res, "studentki", errors)
        p_videos, p_profiles, p_next, p_max = self._unpack_result(p_res, "porno365", errors)

        for profile in s_profiles:
            profile.setdefault("source", "studentki")
        for profile in p_profiles:
            profile.setdefault("source", "porno365")

        merged: list[VideoCard] = []
        max_len = max(len(n_videos), len(s_videos), len(p_videos))
        for idx in range(max_len):
            if idx < len(n_videos):
                merged.append(n_videos[idx])
            if idx < len(s_videos):
                merged.append(s_videos[idx])
            if idx < len(p_videos):
                merged.append(p_videos[idx])

        all_profiles = s_profiles + p_profiles
        fatal_error = (
            "All sources failed" if (not merged and not all_profiles and len(errors) == 3) else None
        )

        return self._build_search_envelope(
            source="all",
            query=query,
            page=page,
            videos=merged,
            profiles=all_profiles,
            counts={
                "noodle": len(n_videos),
                "studentki": len(s_videos),
                "porno365": len(p_videos),
            },
            errors=errors,
            error=fatal_error,
            has_next=n_next or s_next or p_next,
            max_page=(
                None
                if n_next
                else max(
                    (mp for mp in (n_max, s_max, p_max) if mp is not None),
                    default=None,
                )
            ),
        )

    async def browse(
        self,
        source: str,
        path: str = "/videos",
        f: str | None = None,
        page: int = 1,
    ) -> BrowseResult:
        """Browse categories/models on Sex-Studentki or Porno365."""
        if source == "porno365":
            normalized_path = "/" if path == "/videos" else path
            return await self.porno365.browse(path=normalized_path, f=f, page=page)
        return await self.studentki.browse(path=path, f=f, page=page)

    async def get_home_data(self) -> dict[str, Any]:
        """Fetch categories and latest sections for the home page."""
        s_home, p_home = await asyncio.gather(
            self.studentki.get_home_sections(),
            self.porno365.get_home_sections(),
        )
        return {
            "categories": s_home.get("categories") or DEFAULT_CATEGORIES,
            "studentki_latest": (s_home.get("latest") or [])[:8],
            "porno365_latest": (p_home.get("latest") or [])[:8],
        }

    async def get_video(self, source: str, video_id: str) -> VideoDetail | None:
        """Fetch full video details from an explicit source."""
        if source == "studentki":
            return await self.studentki.get_video_by_id(video_id)
        if source == "porno365":
            return await self.porno365.get_video_by_id(video_id)
        if source == "noodle":
            return await self.noodle.get_video_by_id(video_id)
        return None

    async def get_video_auto(self, video_id: str) -> VideoDetail | None:
        """Resolve a video across sources when no explicit source is provided."""
        video = await self.noodle.get_video_by_id(video_id)
        if video is not None:
            return video
        if video_id.isdigit():
            video = await self.porno365.get_video_by_id(video_id)
            if video is not None:
                return video
        return await self.studentki.get_video_by_id(video_id)

    async def resolve_stream(
        self,
        source: str,
        video_id: str,
        quality_index: int = 0,
        force_refresh: bool = False,
    ) -> tuple[str, str, str, AsyncSession, bool] | None:
        """Resolve upstream stream target and session metadata for proxying."""
        clean_id = video_id.strip("/")
        if source == "studentki":
            target = await self.studentki.get_stream_target(clean_id, force_refresh=force_refresh)
            if target is None:
                return None
            return target[0], target[1], clean_id, self.studentki.session, True

        if source == "porno365":
            target = await self.porno365.get_stream_target(
                clean_id, quality_idx=quality_index, force_refresh=force_refresh
            )
            if target is None:
                return None
            return (
                target[0],
                target[1],
                f"porno365_{clean_id}",
                self.porno365.session,
                self.porno365.verify_ssl,
            )

        return None
