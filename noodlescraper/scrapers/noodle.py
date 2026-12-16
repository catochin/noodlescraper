"""Async scraper for NoodleMagazine built on ScraperHttpClient and shared parsing helpers."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from typing import Any, cast
from urllib.parse import quote_plus, urlparse

from curl_cffi.requests import AsyncSession
from curl_cffi.requests.errors import RequestsError
from selectolax.lexbor import LexborHTMLParser, LexborNode

from noodlescraper.core.http_client import ScraperHttpClient
from noodlescraper.core.parsing import (
    extract_img_src,
    format_duration,
    meta_content,
    origin_of,
    parse_duration,
    quality_key,
    slugify,
)
from noodlescraper.models import SearchResult, StreamSource, VideoCard, VideoDetail

logger = logging.getLogger(__name__)

_PLAYLIST_RE = re.compile(r"window\.playlist\s*=\s*")


class NoodleScraper:
    """Async scraper for noodlemagazine.com built on curl-cffi."""

    def __init__(self, impersonate: str = "chrome", timeout: int = 15) -> None:
        self.base_url = "https://noodlemagazine.com"
        self.timeout = timeout
        self.client = ScraperHttpClient(
            name="Noodle",
            base_url=self.base_url,
            impersonate=impersonate,
            timeout=timeout,
            max_clients=20,
            cookies={"age_verification": "1"},
            max_attempts=1,
        )

    @property
    def session(self) -> AsyncSession:
        return self.client.session

    async def close(self) -> None:
        """Release the underlying HTTP session."""
        await self.client.close()

    async def ping(self) -> dict[str, Any]:
        """Measure reachability and latency of the NoodleMagazine origin."""
        t0 = time.perf_counter()
        try:
            resp = await asyncio.wait_for(
                self.client.session.get(self.base_url, timeout=6),
                timeout=7,
            )
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "origin": str(resp.url).rstrip("/"),
                "alive": resp.status_code == 200,
                "status": resp.status_code,
                "latency_ms": ms,
            }
        except (RequestsError, TimeoutError, OSError, ValueError) as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            logger.warning("[Noodle] Ping failed: %s", exc)
            return {
                "origin": self.base_url,
                "alive": False,
                "status": None,
                "latency_ms": ms,
                "error": "Request timed out"
                if isinstance(exc, TimeoutError)
                else "Connection error",
            }

    async def search_videos(
        self,
        query: str,
        page: int = 1,
        with_sources: bool = False,
    ) -> SearchResult:
        """Search for videos on NoodleMagazine using 1-indexed pagination."""
        api_page = max(0, page - 1)
        response = await self.client.get(f"/video/{quote_plus(query)}?p={api_page}")
        if response is None or response.status_code != 200:
            return SearchResult(
                source="noodle",
                query=query,
                page=page,
                videos=[],
                has_next=False,
                error="Failed to load NoodleMagazine page",
            )

        base_url = origin_of(str(response.url)) or self.base_url
        tree = LexborHTMLParser(response.text)
        videos: list[VideoCard] = []
        for node in tree.css(".list_videos .item_link"):
            item = self._parse_listing_item(node)
            if item is not None:
                videos.append(item)

        if with_sources and videos:
            semaphore = asyncio.Semaphore(5)

            async def _enrich(item: VideoCard) -> None:
                async with semaphore:
                    details = await self.get_video_by_id(item["id"])
                if details is None:
                    return
                item["sources"] = details["sources"]
                item["tags"] = details["tags"]
                item["duration"] = details["duration"]
                item["duration_text"] = details["duration_text"]
                item["player_url"] = details["player_url"]

            await asyncio.gather(*(_enrich(item) for item in videos))

        has_next = bool(tree.css_first(".pagination .next, .more_btn") or len(videos) >= 20)
        return SearchResult(
            source="noodle",
            base_url=base_url,
            query=query,
            page=page,
            has_next=has_next,
            videos=videos,
        )

    @staticmethod
    def _parse_listing_item(node: LexborNode) -> VideoCard | None:
        href = node.attributes.get("href")
        if not href:
            return None

        parts = urlparse(href)
        video_id = parts.path.rstrip("/").rsplit("/", 1)[-1]
        if not video_id:
            return None

        image = extract_img_src(node)
        img = node.css_first("img")

        title = "Untitled"
        title_node = node.css_first(".i_info .title")
        if title_node is not None:
            title = title_node.text(strip=True) or title
        elif img is not None:
            title = img.attributes.get("alt") or title

        time_node = node.css_first(".m_time")
        duration_seconds = (
            parse_duration(time_node.text(strip=True)) if time_node is not None else None
        )

        return VideoCard(
            id=video_id,
            source="noodle",
            title=title,
            image=image,
            duration=duration_seconds,
            duration_text=format_duration(duration_seconds),
            views=None,
            models=[],
        )

    async def get_video_by_id(self, video_id: str) -> VideoDetail | None:
        """Fetch full video metadata and playable sources by NoodleMagazine ID."""
        clean_id = video_id.strip("/")
        response = await self.client.get(f"/watch/{clean_id}")
        if response is None or response.status_code != 200:
            return None

        video_page_url = str(response.url)
        base_url = origin_of(video_page_url) or self.base_url
        tree = LexborHTMLParser(response.text)

        raw_player_url = meta_content(tree, 'meta[property="og:video"]')
        if not raw_player_url:
            return None

        base_parts = urlparse(base_url)
        player_url = (
            urlparse(raw_player_url)
            ._replace(scheme=base_parts.scheme, netloc=base_parts.netloc)
            .geturl()
        )

        title = meta_content(tree, 'meta[property="og:title"]') or "Untitled"
        image = meta_content(tree, 'meta[property="og:image"]') or ""

        tags = [
            tag.strip()
            for node in tree.css('meta[property="video:tag"]')
            for tag in (node.attributes.get("content") or "").split(",")
            if tag.strip()
        ]

        duration: int | None = None
        raw_duration = meta_content(tree, 'meta[property="video:duration"]') or ""
        if raw_duration.isdigit():
            duration = int(raw_duration)

        player_response = await self.client.get(player_url, referer=video_page_url)
        if player_response is None or player_response.status_code != 200:
            return None

        playlist = self.parse_playlist(player_response.text, clean_id)
        if playlist is None:
            return None

        raw_sources = playlist.get("sources")
        sources_list = (
            [cast(StreamSource, src) for src in raw_sources if isinstance(src, dict)]
            if isinstance(raw_sources, list)
            else []
        )
        sources = sorted(sources_list, key=quality_key, reverse=True)

        return VideoDetail(
            id=clean_id,
            source="noodle",
            title=title,
            image=image,
            duration=duration,
            duration_text=format_duration(duration),
            sources=sources,
            tags=tags,
            actors=[],
            timecodes=[],
            related=[],
            player_url=player_url,
            file_name=slugify(title),
            comments=[],
        )

    @staticmethod
    def parse_playlist(html: str, video_id: str) -> dict[str, Any] | None:
        """Extract the window.playlist JSON object from the NoodleMagazine player page."""
        tree = LexborHTMLParser(html)
        decoder = json.JSONDecoder()
        for script in tree.css("script"):
            text = script.text(deep=True)
            match = _PLAYLIST_RE.search(text)
            if not match:
                continue
            try:
                data, _ = decoder.raw_decode(text[match.end() :])
            except json.JSONDecodeError:
                continue
            if isinstance(data, dict):
                return {"id": video_id, **data}
        return None
