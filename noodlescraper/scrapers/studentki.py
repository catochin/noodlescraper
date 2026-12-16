"""Async scraper and mirror validators for Sex-Studentki."""

from __future__ import annotations

import asyncio
import base64
import logging
import re
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from curl_cffi.requests import AsyncSession
from selectolax.lexbor import LexborHTMLParser, LexborNode

from noodlescraper.core.http_client import ScraperHttpClient, TTLCache
from noodlescraper.core.parsing import (
    abs_url,
    direct_text,
    extract_img_src,
    format_duration,
    meta_content,
    origin_of,
    parse_duration,
    parse_iso_duration,
    slugify,
)
from noodlescraper.models import (
    BrowseResult,
    FilterOption,
    MirrorProvider,
    NamedLink,
    ProfileCard,
    SearchResult,
    SortLink,
    StreamSource,
    Timecode,
    VideoCard,
    VideoDetail,
)

logger = logging.getLogger(__name__)

DEFAULT_CATEGORIES: list[dict[str, str]] = [
    {"name": "Красивый секс", "path": "/hq-porn"},
    {"name": "Русское", "path": "/rus"},
    {"name": "Анал", "path": "/anal"},
    {"name": "Русское домашнее", "path": "/home-rus"},
    {"name": "Альтушки", "path": "/alt-girl"},
    {"name": "Измена", "path": "/cheating"},
    {"name": "Жёсткое", "path": "/rough"},
    {"name": "Мамочки", "path": "/milfs"},
    {"name": "Большие сиськи", "path": "/big-tits"},
    {"name": "Женские оргазмы", "path": "/woman-orgasms"},
    {"name": "Кончают внутрь", "path": "/creampie"},
    {"name": "Русское и разговоры", "path": "/talking-rus"},
]

FEED_SHORTCUTS: dict[str, str] = {
    "trending": "/videos/trending",
    "popular": "/videos/feed",
    "feed": "/videos/feed",
    "new": "/videos",
    "latest": "/videos",
}

_VPS_LINK_RE = re.compile(r"vps_player_link_url\s*=\s*['\"]([^'\"]+)['\"]")
_VIDEO_DURATION_RE = re.compile(r"VIDEO_DURATION\s*=\s*['\"](\d+)['\"]")
_INIT_DOWNLOADER_RE = re.compile(r"initDownloader\(['\"]([A-Za-z0-9+/=_-]+)['\"]\)")


def is_valid_studentki(status_code: int, html: str) -> bool:
    """Validate that an HTTP response is a real Sex-Studentki mirror page."""
    if status_code != 200 or not html or "Just a moment..." in html:
        return False
    low = html.lower()
    return "video trailer" in low and (
        "/video/" in low or "sex-studentki" in low or "categories-page" in low
    )


class SexStudentkiScraper:
    """Async scraper for sex-studentki mirrors with automatic mirror failover."""

    def __init__(
        self,
        mirror_manager: MirrorProvider,
        impersonate: str = "chrome",
        timeout: int = 15,
    ) -> None:
        self.mirrors = mirror_manager
        self.timeout = timeout
        self.client = ScraperHttpClient(
            name="Studentki",
            mirror_provider=mirror_manager,
            impersonate=impersonate,
            timeout=timeout,
            max_clients=30,
            verify_ssl=True,
        )
        self._stream_cache: TTLCache[tuple[str, str]] = TTLCache(max_size=256, ttl_seconds=900.0)
        self._home_cache: TTLCache[dict[str, Any]] = TTLCache(max_size=4, ttl_seconds=300.0)

    @property
    def session(self) -> AsyncSession:
        return self.client.session

    def invalidate_caches(self) -> None:
        """Clear cached homepage and stream targets (e.g. after mirror switch)."""
        self._home_cache.clear()
        self._stream_cache.clear()

    async def close(self) -> None:
        await self.client.close()

    @staticmethod
    def _parse_video_card(node: LexborNode, base_url: str) -> VideoCard | None:
        link = node.css_first("a[href]")
        if link is None:
            return None
        href = link.attributes.get("href") or ""
        path = urlparse(href).path.strip("/")
        if not path.startswith("video/"):
            return None
        video_id = path[len("video/") :]
        if not video_id:
            return None

        image = extract_img_src(node, base_url, selector="img.image") or extract_img_src(
            node, base_url
        )
        img = node.css_first("img.image") or node.css_first("img")

        title = "Untitled"
        title_node = node.css_first("h3 .title") or node.css_first(".title")
        if title_node is not None:
            title = title_node.text(strip=True) or title
        elif img is not None:
            title = img.attributes.get("alt") or title

        duration_text: str | None = None
        views: str | None = None
        for col in node.css(".info-column"):
            if col.css_first(".icon-clock") is not None:
                for sp in col.css("span"):
                    txt = sp.text(strip=True)
                    if ":" in txt:
                        duration_text = txt
                        break
            elif col.css_first(".icon-eye") is not None:
                for sp in col.css("span"):
                    txt = sp.text(strip=True)
                    if txt:
                        views = txt
                        break

        duration_seconds = parse_duration(duration_text)
        models = [
            m.text(strip=True) for m in node.css(".column-model .model-name") if m.text(strip=True)
        ]

        return VideoCard(
            id=video_id,
            numeric_id=node.attributes.get("id"),
            source="studentki",
            title=title,
            image=image,
            duration=duration_seconds,
            duration_text=format_duration(duration_seconds) or duration_text,
            views=views,
            models=models,
            url=abs_url(base_url, href),
        )

    @staticmethod
    def _parse_profile_card(node: LexborNode, base_url: str) -> ProfileCard | None:
        link = node.css_first("a[href]")
        if link is None:
            return None
        href = link.attributes.get("href") or ""
        if not href:
            return None
        path = unquote(urlparse(href).path)

        title_node = node.css_first(".title")
        name = title_node.text(strip=True) if title_node is not None else ""
        if not name:
            return None

        image = extract_img_src(node, base_url, selector="img.image") or extract_img_src(
            node, base_url
        )

        count: str | None = None
        views: str | None = None
        for col in node.css(".info-column"):
            if col.css_first(".icon-videocam") is not None:
                sp = col.css_first("span")
                if sp is not None:
                    count = sp.text(strip=True)
            elif col.css_first(".icon-eye") is not None:
                sp = col.css_first("span")
                if sp is not None:
                    views = sp.text(strip=True)

        return ProfileCard(
            source="studentki",
            name=name,
            path=path,
            count=count,
            views=views,
            image=image,
        )

    @staticmethod
    def _parse_listing_meta(tree: LexborHTMLParser, current_page: int) -> dict[str, Any]:
        sort_links: list[SortLink] = []
        for a in tree.css(".sort-links a.sort-link"):
            href = a.attributes.get("href") or ""
            label = a.text(strip=True) or ("Лента" if "feed" in href else "Сортировка")
            parsed = urlparse(href)
            sort_links.append(
                SortLink(
                    label=label,
                    path=unquote(parsed.path),
                    f=parse_qs(parsed.query).get("f", [""])[0],
                    selected="selected" in (a.attributes.get("class") or ""),
                )
            )

        filters: list[FilterOption] = []
        for el in tree.css(".filters-block a.filter, .filters-block button.filter"):
            cls = el.attributes.get("class") or ""
            is_selected = "filter-selected" in cls
            href = el.attributes.get("href") or ""
            badge = el.css_first(".badge")
            count = badge.text(strip=True) if badge is not None else None
            label = direct_text(el)

            target_path = ""
            target_f = ""
            if href:
                parsed = urlparse(href)
                target_path = unquote(parsed.path)
                target_f = parse_qs(parsed.query).get("f", [""])[0]

            filters.append(
                FilterOption(
                    label=label,
                    path=target_path,
                    f=target_f,
                    count=count,
                    selected=is_selected,
                    is_category="filter-category" in cls,
                )
            )

        max_page = 1
        for a in tree.css(".pagination a.pagenav"):
            txt = a.text(strip=True)
            if txt.isdigit():
                max_page = max(max_page, int(txt))

        desc_node = tree.css_first(".videos-page .description.block")
        description = desc_node.text(strip=True) if desc_node is not None else ""
        title_node = tree.css_first("title")
        page_title = title_node.text(strip=True) if title_node is not None else "Sex-Studentki"

        return {
            "sort_links": sort_links,
            "filters": filters,
            "max_page": max(max_page, current_page) if max_page > 1 else 1,
            "has_next": max_page > current_page,
            "description": description,
            "page_title": page_title,
        }

    @staticmethod
    def extract_stream_url(
        html: str,
        tree: LexborHTMLParser | None = None,
    ) -> str | None:
        parsed_tree = tree or LexborHTMLParser(html)
        src_el = parsed_tree.css_first("video#player source[src]")
        if src_el is not None:
            raw = src_el.attributes.get("src")
            if raw:
                return raw
        match = _VPS_LINK_RE.search(html)
        if match:
            return match.group(1)
        return None

    async def get_home_sections(self, use_cache: bool = True) -> dict[str, Any]:
        version = self.client.origin_version
        if use_cache:
            cached = self._home_cache.get("home", version=version)
            if cached is not None:
                return cached

        resp = await self.client.get("/")
        if resp is None or resp.status_code != 200:
            return {
                "base_url": self.client.active_origin,
                "categories": DEFAULT_CATEGORIES,
                "feed": [],
                "latest": [],
                "trending": [],
            }

        base_url = origin_of(str(resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(resp.text)

        categories: list[NamedLink] = []
        seen_cats: set[str] = set()
        for a in tree.css(".categories-page .category a"):
            href = a.attributes.get("href") or ""
            label_node = a.css_first(".label")
            name = label_node.text(strip=True) if label_node is not None else a.text(strip=True)
            cnt = a.css_first(".badge-count")
            if href and href not in seen_cats:
                seen_cats.add(href)
                categories.append(
                    NamedLink(
                        name=name,
                        path=unquote(href),
                        count=cnt.text(strip=True) if cnt is not None else None,
                        image=extract_img_src(a, base_url),
                    )
                )

        for a in tree.css(".submenu a.submenu-item"):
            href = a.attributes.get("href") or ""
            name = a.text(strip=True)
            if not href or href in ("/videos", "/categories", "/models"):
                continue
            if href not in seen_cats and "mobile-button" not in (a.attributes.get("class") or ""):
                seen_cats.add(href)
                categories.append(
                    NamedLink(
                        name=name,
                        path=unquote(href),
                        count=None,
                        image="",
                    )
                )

        sections: dict[str, list[VideoCard]] = {"feed": [], "latest": [], "trending": []}
        for sec_id in ("feed", "latest", "trending"):
            container = tree.css_first(f"#{sec_id}")
            if container is None:
                continue
            for node in container.css("div.video.trailer"):
                item = self._parse_video_card(node, base_url)
                if item is not None:
                    sections[sec_id].append(item)

        data: dict[str, Any] = {
            "base_url": base_url,
            "categories": categories or DEFAULT_CATEGORIES,
            **sections,
        }
        self._home_cache.set("home", data, version=self.client.origin_version)
        return data

    async def browse(
        self,
        path: str = "/videos",
        f: str | None = None,
        page: int = 1,
    ) -> BrowseResult:
        clean_path = "/" + path.strip("/")
        if clean_path == "/":
            clean_path = "/videos"

        encoded_path = quote(clean_path, safe="/")
        query_parts: list[str] = []
        if f:
            query_parts.append(f"f={quote(f, safe=',')}")
        if page > 1:
            query_parts.append(f"page={page}")
        full_path = encoded_path + (f"?{'&'.join(query_parts)}" if query_parts else "")

        resp = await self.client.get(full_path)
        if resp is None or resp.status_code != 200:
            return BrowseResult(
                source="studentki",
                error="Failed to load Sex-Studentki listing",
                path=clean_path,
                f=f or "",
                page=page,
                videos=[],
                filters=[],
                sort_links=[],
                has_next=False,
                max_page=page,
            )

        base_url = origin_of(str(resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(resp.text)
        videos: list[VideoCard] = []
        for node in tree.css(".videos-page div.video.trailer"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                videos.append(item)

        meta = self._parse_listing_meta(tree, page)
        return BrowseResult(
            source="studentki",
            base_url=base_url,
            path=clean_path,
            f=f or "",
            page=page,
            videos=videos,
            filters=meta["filters"],
            sort_links=meta["sort_links"],
            has_next=meta["has_next"],
            max_page=meta["max_page"],
            description=meta["description"],
            page_title=meta["page_title"],
        )

    async def search_videos(self, query: str, page: int = 1) -> SearchResult:
        q_clean = query.strip()
        shortcut = FEED_SHORTCUTS.get(q_clean.lower())
        if shortcut:
            res = await self.browse(path=shortcut, page=page)
            return SearchResult(
                source="studentki",
                base_url=res.get("base_url", self.client.active_origin),
                query=query,
                page=page,
                videos=res["videos"],
                profiles=[],
                has_next=res["has_next"],
                max_page=res["max_page"],
                error=res.get("error"),
            )

        referer_path = f"/search?q={quote(q_clean)}"
        endpoint = "/search/?is_ajax=1&action=load_data"
        if page > 1:
            endpoint += f"&page={page}"

        resp = await self.client.post(
            endpoint,
            data={"query": q_clean},
            referer=referer_path,
        )
        if resp is None or resp.status_code != 200:
            return SearchResult(
                source="studentki",
                error="Failed to search Sex-Studentki",
                query=query,
                page=page,
                videos=[],
                profiles=[],
                has_next=False,
            )

        base_url = origin_of(str(resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(resp.text)
        meta = self._parse_listing_meta(tree, page)

        if page > 1 and not tree.css(".pagination a.pagenav"):
            return SearchResult(
                source="studentki",
                base_url=base_url,
                query=query,
                page=page,
                videos=[],
                profiles=[],
                has_next=False,
                max_page=1,
            )

        videos: list[VideoCard] = []
        for node in tree.css("div.video.trailer"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                videos.append(item)

        profiles: list[ProfileCard] = []
        for node in tree.css("div.video.category-styled"):
            prof = self._parse_profile_card(node, base_url)
            if prof is not None:
                profiles.append(prof)

        return SearchResult(
            source="studentki",
            base_url=base_url,
            query=query,
            page=page,
            videos=videos,
            profiles=profiles,
            has_next=meta["has_next"],
            max_page=meta["max_page"],
        )

    async def get_video_by_id(self, video_id: str) -> VideoDetail | None:
        clean_id = video_id.strip("/").removeprefix("video/")

        resp = await self.client.get(f"/video/{clean_id}")
        if resp is None or resp.status_code != 200:
            return None

        video_page_url = str(resp.url)
        base_url = origin_of(video_page_url) or self.client.active_origin
        html = resp.text
        tree = LexborHTMLParser(html)

        h1 = tree.css_first('h1[itemprop="name"]')
        title = (
            meta_content(tree, 'meta[property="og:title"]')
            or (h1.text(strip=True) if h1 is not None else None)
            or "Untitled"
        )

        player_el = tree.css_first("video#player")
        poster_attr = player_el.attributes.get("poster") if player_el is not None else None
        raw_img = poster_attr or meta_content(tree, 'meta[property="og:image"]') or ""
        image = abs_url(base_url, raw_img)

        duration: int | None = None
        m_dur = _VIDEO_DURATION_RE.search(html)
        if m_dur:
            duration = int(m_dur.group(1))
        else:
            duration = parse_iso_duration(meta_content(tree, 'meta[itemprop="duration"]'))

        views_el = tree.css_first(".views-block")
        views = views_el.text(strip=True) if views_el is not None else None

        desc_el = tree.css_first(".description-text")
        description = desc_el.text(strip=True) if desc_el is not None else ""

        actors: list[NamedLink] = []
        for a in tree.css(".parameters a.tag-modifier"):
            href = a.attributes.get("href") or ""
            name_node = a.css_first("[itemprop='name']") or a.css_first(".label")
            name = name_node.text(strip=True) if name_node is not None else a.text(strip=True)
            unquoted_href = unquote(href)
            kind = "model"
            if "/автор/" in unquoted_href:
                kind = "author"
            elif "/студия/" in unquoted_href:
                kind = "studio"
            if name:
                actors.append(NamedLink(name=name, kind=kind, path=unquoted_href))

        tag_links: list[NamedLink] = []
        seen_tags: set[str] = set()
        tag_nodes = tree.css(".tags-alt a.button") or tree.css(".tags a.button")
        for a in tag_nodes:
            name = a.text(strip=True)
            href = a.attributes.get("href") or ""
            if name and name not in seen_tags:
                seen_tags.add(name)
                tag_links.append(NamedLink(name=name, path=unquote(href)))

        timecodes: list[Timecode] = []
        for tc in tree.css(".timecode-line .timecode-line-image"):
            sec_raw = tc.attributes.get("data-time") or ""
            if not sec_raw.isdigit():
                continue
            seconds = int(sec_raw)
            t_el = tc.css_first(".timecode-time")
            l_el = tc.css_first(".timecode-label")
            timecodes.append(
                Timecode(
                    seconds=seconds,
                    time_text=(
                        t_el.text(strip=True) if t_el is not None else format_duration(seconds)
                    ),
                    label=l_el.text(strip=True) if l_el is not None else "",
                )
            )

        related: list[VideoCard] = []
        for node in tree.css(".videos-page.mini div.video.mini"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                related.append(item)

        raw_stream = self.extract_stream_url(html, tree=tree)
        if not raw_stream:
            raw_stream = await self._fetch_download_link(clean_id, video_page_url)
        if not raw_stream:
            return None

        abs_stream = abs_url(base_url, raw_stream)
        self._stream_cache.set(
            clean_id,
            (abs_stream, video_page_url),
            version=self.client.origin_version,
        )

        proxy_url = f"/stream/studentki/{clean_id}"
        return VideoDetail(
            id=clean_id,
            source="studentki",
            title=title,
            image=image,
            description=description,
            views=views,
            duration=duration,
            duration_text=format_duration(duration),
            actors=actors,
            tags=[t["name"] for t in tag_links],
            tag_links=tag_links,
            timecodes=timecodes,
            related=related,
            player_url=None,
            stream_url=proxy_url,
            upstream_stream_url=abs_stream,
            file_name=slugify(clean_id),
            sources=[
                StreamSource(
                    label="MP4",
                    file=proxy_url,
                    download_file=f"{proxy_url}?download=1",
                )
            ],
        )

    async def _fetch_download_link(self, clean_id: str, referer: str) -> str | None:
        resp = await self.client.get(f"/download/{clean_id}", referer=referer)
        if resp is None or resp.status_code != 200:
            return None
        tree = LexborHTMLParser(resp.text)
        btn = tree.css_first("a.download-button[href]")
        if btn is not None:
            return btn.attributes.get("href")
        match = _INIT_DOWNLOADER_RE.search(resp.text)
        if match:
            try:
                return base64.b64decode(match.group(1)).decode("utf-8", errors="ignore")
            except (ValueError, UnicodeDecodeError):
                return None
        return None

    async def get_stream_target(
        self,
        video_id: str,
        force_refresh: bool = False,
    ) -> tuple[str, str] | None:
        clean_id = video_id.strip("/")
        version = self.client.origin_version
        if not force_refresh:
            cached = self._stream_cache.get(clean_id, version=version)
            if cached is not None:
                return cached
        details = await self.get_video_by_id(clean_id)
        if details is None:
            return None
        return self._stream_cache.get(clean_id, version=self.client.origin_version)


async def test_studentki_origin(
    session: AsyncSession,
    origin: str,
    home_html: str,
) -> tuple[bool, str | None]:
    """Live functional API check on resolved origin for Sex-Studentki."""
    tree = LexborHTMLParser(home_html)
    first_id: str | None = None
    for node in tree.css("div.video.trailer"):
        card = SexStudentkiScraper._parse_video_card(node, origin)
        if card is not None:
            first_id = card["id"]
            break

    if not first_id:
        return False, "API test: no /video/ cards parsed on homepage"

    search_req = session.post(
        f"{origin}/search/?is_ajax=1&action=load_data",
        data={"query": "секс"},
        headers={
            "Origin": origin,
            "Referer": f"{origin}/search?q=%D1%81%D0%B5%D0%BA%D1%81",
        },
        allow_redirects=True,
        timeout=5,
    )
    video_req = session.get(
        f"{origin}/video/{first_id}",
        allow_redirects=True,
        timeout=5,
    )
    s_resp, v_resp = await asyncio.gather(search_req, video_req, return_exceptions=True)

    if isinstance(s_resp, asyncio.CancelledError):
        raise s_resp
    if isinstance(v_resp, asyncio.CancelledError):
        raise v_resp

    if isinstance(s_resp, BaseException) or s_resp.status_code != 200:
        return False, "API test: AJAX search failed"
    s_tree = LexborHTMLParser(s_resp.text)
    search_hits = [
        card
        for node in s_tree.css("div.video.trailer")
        if (card := SexStudentkiScraper._parse_video_card(node, origin)) is not None
    ]
    if not search_hits:
        return False, "API test: AJAX search returned 0 cards"

    if isinstance(v_resp, BaseException) or v_resp.status_code != 200:
        return False, "API test: video page failed"
    v_tree = LexborHTMLParser(v_resp.text)
    if (
        SexStudentkiScraper.extract_stream_url(v_resp.text, tree=v_tree) is None
        and v_tree.css_first("video#player") is None
    ):
        return False, "API test: video player not found"

    return True, None
