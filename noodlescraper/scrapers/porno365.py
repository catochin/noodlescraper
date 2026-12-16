"""Async scraper and mirror validators for Porno365."""

from __future__ import annotations

import asyncio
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
    quality_key,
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

DEFAULT_PORNO365_CATEGORIES: list[dict[str, str]] = [
    {"name": "Русское", "path": "/russkoe"},
    {"name": "Анал", "path": "/anal"},
    {"name": "Большие сиськи", "path": "/bolshie-siski"},
    {"name": "Домашнее", "path": "/domashnee"},
    {"name": "Измена", "path": "/izmena"},
    {"name": "Мамки", "path": "/mamki"},
    {"name": "Молодые", "path": "/molodye"},
    {"name": "Минет", "path": "/minet"},
    {"name": "Азиатки", "path": "/asian"},
    {"name": "Групповое", "path": "/groupsex"},
    {"name": "Кастинг", "path": "/kasting"},
    {"name": "Премиум", "path": "/premium"},
]

PORNO365_SHORTCUTS: dict[str, str] = {
    "trending": "/popular/week",
    "popular": "/popular/week",
    "toprated": "/toprated/week",
    "new": "/",
    "latest": "/",
}

_CC_ONCLICK_RE = re.compile(r"getVideosCC\(\s*['\"]([^'\"]+)['\"]\s*\)")
_SOURCES_BLOCK_RE = re.compile(r"sources\s*:\s*\[(.*?)\]\s*,", re.DOTALL)
_SOURCE_OBJECT_RE = re.compile(r"\{([^}]+)\}")
_SOURCE_FILE_RE = re.compile(r"""file\s*:\s*["']([^"']+)["']""")
_SOURCE_LABEL_RE = re.compile(r"""label\s*:\s*["']([^"']+)["']""")
_JW_IMAGE_RE = re.compile(r'jwplayer\("player_div"\)\.setup\(\{\s*image\s*:\s*[\'"]([^\'"]+)[\'"]')
_PEREMOTKA_RE = re.compile(r"peremotka\((\d+)\)")


def is_valid_porno365(status_code: int, html: str) -> bool:
    """Validate that an HTTP response is a real Porno365 mirror page."""
    if status_code != 200 or not html or "Just a moment..." in html:
        return False
    low = html.lower()
    return "video_block" in low and (
        "/movie/" in low or "video-content" in low or "porno365" in low
    )


def _parse_cc_onclick(attr: str | None) -> tuple[str, str]:
    if not attr:
        return "", ""
    match = _CC_ONCLICK_RE.search(attr)
    if not match:
        return "", ""
    parsed = urlparse(match.group(1))
    return unquote(parsed.path), parse_qs(parsed.query).get("cc", [""])[0]


class Porno365Scraper:
    """Async scraper for Porno365 mirrors with configurable SSL verification."""

    def __init__(
        self,
        mirror_manager: MirrorProvider,
        impersonate: str = "chrome",
        timeout: int = 15,
        verify_ssl: bool = False,
    ) -> None:
        self.mirrors = mirror_manager
        self.timeout = timeout
        self.verify_ssl = verify_ssl
        self.client = ScraperHttpClient(
            name="Porno365",
            mirror_provider=mirror_manager,
            impersonate=impersonate,
            timeout=timeout,
            max_clients=30,
            verify_ssl=verify_ssl,
        )
        self._stream_cache: TTLCache[tuple[list[dict[str, str]], str]] = TTLCache(
            max_size=256, ttl_seconds=900.0
        )
        self._home_cache: TTLCache[dict[str, Any]] = TTLCache(max_size=4, ttl_seconds=300.0)
        self._search_next_cache: TTLCache[str] = TTLCache(max_size=256, ttl_seconds=600.0)

    @property
    def session(self) -> AsyncSession:
        return self.client.session

    def invalidate_caches(self) -> None:
        """Clear cached homepage, stream targets, and search next-page pointers."""
        self._home_cache.clear()
        self._stream_cache.clear()
        self._search_next_cache.clear()

    async def close(self) -> None:
        await self.client.close()

    @staticmethod
    def _parse_video_card(node: LexborNode, base_url: str) -> VideoCard | None:
        link = node.css_first("a.image[href]") or node.css_first("a[href]")
        if link is None:
            return None
        href = link.attributes.get("href") or ""
        path = urlparse(href).path.strip("/")
        if not path.startswith("movie/"):
            return None
        video_id = path[len("movie/") :].split("/", 1)[0]
        if not video_id:
            return None

        image = extract_img_src(node, base_url)
        img = node.css_first("img")

        title = "Untitled"
        p_node = link.css_first("p")
        if p_node is not None:
            title = p_node.text(strip=True) or title
        elif img is not None:
            title = img.attributes.get("alt") or title

        dur_node = node.css_first("span.duration")
        duration_text = dur_node.text(strip=True) if dur_node is not None else None
        duration_seconds = parse_duration(duration_text)

        views_node = node.css_first("span.video_views")
        views = views_node.text(strip=True) if views_node is not None else None

        rating_node = node.css_first("span.mini-rating")
        rating = rating_node.text(strip=True) if rating_node is not None else None

        return VideoCard(
            id=video_id,
            source="porno365",
            title=title,
            image=image,
            duration=duration_seconds,
            duration_text=format_duration(duration_seconds) or duration_text,
            views=views,
            rating=rating,
            models=[],
            url=abs_url(base_url, href),
        )

    @staticmethod
    def _parse_model_card(node: LexborNode, base_url: str) -> ProfileCard | None:
        link = node.css_first("a[href]")
        if link is None:
            return None
        href = link.attributes.get("href") or ""
        if not href:
            return None
        path = unquote(urlparse(href).path)

        rus = node.css_first(".model_rus_name")
        eng = node.css_first(".model_eng_name")
        img = node.css_first("img")
        name = (
            (rus.text(strip=True) if rus is not None else "")
            or (eng.text(strip=True) if eng is not None else "")
            or (img.attributes.get("alt") if img is not None else "")
            or ""
        )
        if not name:
            return None

        image = extract_img_src(node, base_url)
        cnt_node = node.css_first(".cnt_span")
        count = cnt_node.text(strip=True) if cnt_node is not None else None

        return ProfileCard(
            source="porno365",
            name=name,
            eng_name=eng.text(strip=True) if eng is not None else "",
            path=path,
            count=count,
            image=image,
        )

    @staticmethod
    def _parse_listing_meta(tree: LexborHTMLParser, current_page: int) -> dict[str, Any]:
        sort_links: list[SortLink] = []
        for div in tree.css(".stext_wrapper .div_sort"):
            is_selected = "active_sort" in (div.attributes.get("class") or "")
            sp = div.css_first("span[onclick]")
            if sp is not None:
                path, cc = _parse_cc_onclick(sp.attributes.get("onclick"))
                if path:
                    sort_links.append(
                        SortLink(
                            label=sp.text(strip=True),
                            path=path,
                            f=cc,
                            selected=is_selected,
                        )
                    )
                continue

            sub_links = div.css("ul.sort_ul a[href]")
            if sub_links:
                group_node = div.css_first("span") or div
                group_title = group_node.text(strip=True)
                for a in sub_links:
                    parsed = urlparse(a.attributes.get("href") or "")
                    lbl = a.text(strip=True)
                    sort_links.append(
                        SortLink(
                            label=f"{group_title}: {lbl}" if group_title else lbl,
                            path=unquote(parsed.path) or "/",
                            f=parse_qs(parsed.query).get("cc", [""])[0],
                            selected=False,
                        )
                    )
            else:
                direct_a = div.css_first("a[href]")
                if direct_a is not None:
                    parsed = urlparse(direct_a.attributes.get("href") or "")
                    sort_links.append(
                        SortLink(
                            label=direct_a.text(strip=True),
                            path=unquote(parsed.path) or "/",
                            f=parse_qs(parsed.query).get("cc", [""])[0],
                            selected=is_selected,
                        )
                    )

        filters: list[FilterOption] = []
        for act in tree.css(".video-cats-active span[onclick]"):
            path, cc = _parse_cc_onclick(act.attributes.get("onclick"))
            lbl = act.text(strip=True)
            if lbl:
                filters.append(
                    FilterOption(
                        label=lbl,
                        path=path or "/",
                        f=cc,
                        count=None,
                        selected=True,
                        is_category=False,
                    )
                )

        for sl in tree.css(".horizontal-scroll span.slide"):
            onclick = sl.attributes.get("data-click") or sl.attributes.get("onclick")
            path, cc = _parse_cc_onclick(onclick)
            if not path:
                continue
            cnt_node = sl.css_first(".dopcat_cnt")
            count = cnt_node.text(strip=True) if cnt_node is not None else None
            label = direct_text(sl)
            filters.append(
                FilterOption(
                    label=label,
                    path=path,
                    f=cc,
                    count=count,
                    selected=False,
                    is_category=False,
                )
            )

        next_node = tree.css_first(".navigation .next_link")
        next_href = ""
        if next_node is not None:
            next_href = (
                next_node.attributes.get("data-href") or next_node.attributes.get("href") or ""
            )

        desc_node = tree.css_first(".cat_description")
        description = desc_node.text(strip=True) if desc_node is not None else ""
        h1_node = tree.css_first("#content h1")
        title_node = tree.css_first("title")
        page_title = (
            (h1_node.text(strip=True) if h1_node is not None else "")
            or (title_node.text(strip=True) if title_node is not None else "")
            or "Porno365"
        )

        return {
            "sort_links": sort_links,
            "filters": filters,
            "has_next": next_node is not None,
            "next_href": next_href,
            "max_page": current_page + (1 if next_node is not None else 0),
            "description": description,
            "page_title": page_title,
        }

    @staticmethod
    def extract_stream_sources(
        html: str,
        tree: LexborHTMLParser | None = None,
    ) -> list[dict[str, str]]:
        """Extract JWPlayer multi-quality sources or og:video fallback, sorted highest-first."""
        upstream_sources: list[dict[str, str]] = []
        m_sources = _SOURCES_BLOCK_RE.search(html)
        if m_sources:
            for block_m in _SOURCE_OBJECT_RE.finditer(m_sources.group(1)):
                block = block_m.group(1)
                m_file = _SOURCE_FILE_RE.search(block)
                m_label = _SOURCE_LABEL_RE.search(block)
                if m_file:
                    upstream_sources.append(
                        {
                            "label": m_label.group(1) if m_label else "MP4",
                            "upstream_url": m_file.group(1),
                        }
                    )

        if not upstream_sources:
            parsed_tree = tree or LexborHTMLParser(html)
            og_vid_url = meta_content(parsed_tree, 'meta[property="og:video"]') or meta_content(
                parsed_tree, 'meta[itemprop="contentUrl"]'
            )
            if og_vid_url:
                upstream_sources.append(
                    {
                        "label": "720p HD",
                        "upstream_url": og_vid_url,
                    }
                )

        upstream_sources.sort(key=quality_key, reverse=True)
        return upstream_sources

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
                "categories": DEFAULT_PORNO365_CATEGORIES,
                "latest": [],
            }

        base_url = origin_of(str(resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(resp.text)

        categories: list[NamedLink] = []
        seen_paths: set[str] = set()
        for a in tree.css("#menu ul.top-menu li a"):
            href = a.attributes.get("href") or ""
            path = unquote(urlparse(href).path)
            name = a.text(strip=True)
            if not path or path == "/categories" or path in seen_paths or not name:
                continue
            seen_paths.add(path)
            categories.append(NamedLink(name=name, path=path, count=None, image=""))

        latest: list[VideoCard] = []
        for node in tree.css("#video-content li.video_block"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                latest.append(item)

        data: dict[str, Any] = {
            "base_url": base_url,
            "categories": categories or DEFAULT_PORNO365_CATEGORIES,
            "latest": latest,
        }
        self._home_cache.set("home", data, version=self.client.origin_version)
        return data

    async def browse(
        self,
        path: str = "/",
        f: str | None = None,
        page: int = 1,
    ) -> BrowseResult:
        """Browse Porno365 categories/models, mapping unified `f` filter to `cc=`."""
        clean_path = "/" + path.strip("/") if path.strip("/") else "/"
        if page > 1:
            target_path = f"/{page}" if clean_path == "/" else f"{clean_path.rstrip('/')}/{page}"
        else:
            target_path = clean_path

        encoded_path = quote(target_path, safe="/")
        if f:
            encoded_path += f"?cc={quote(f, safe=',')}"

        resp = await self.client.get(encoded_path)
        if resp is None or resp.status_code != 200:
            return BrowseResult(
                source="porno365",
                error="Failed to load Porno365 listing",
                path=clean_path,
                f=f or "",
                page=page,
                videos=[],
                models_grid=[],
                filters=[],
                sort_links=[],
                has_next=False,
                max_page=page,
            )

        base_url = origin_of(str(resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(resp.text)

        videos: list[VideoCard] = []
        for node in tree.css("#video-content li.video_block"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                videos.append(item)

        models_grid: list[ProfileCard] = []
        if not videos:
            for node in tree.css(".list_of_models .item_model"):
                m_item = self._parse_model_card(node, base_url)
                if m_item is not None:
                    models_grid.append(m_item)

        meta = self._parse_listing_meta(tree, page)
        return BrowseResult(
            source="porno365",
            base_url=base_url,
            path=clean_path,
            f=f or "",
            page=page,
            videos=videos,
            models_grid=models_grid,
            filters=meta["filters"],
            sort_links=meta["sort_links"],
            has_next=meta["has_next"],
            max_page=meta["max_page"],
            description=meta["description"],
            page_title=meta["page_title"],
            next_href=meta["next_href"],
        )

    async def search_models(self, query: str) -> list[ProfileCard]:
        q_clean = query.strip()
        if not q_clean:
            return []
        resp = await self.client.get(
            f"/?do=ajax&action=searchModel&model={quote(q_clean)}",
            referer="/models",
        )
        if resp is None or resp.status_code != 200:
            return []

        base_url = origin_of(str(resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(resp.text)
        models: list[ProfileCard] = []
        for node in tree.css("div.item_model"):
            item = self._parse_model_card(node, base_url)
            if item is not None:
                models.append(item)
        return models

    async def _resolve_search_page_path(
        self,
        q_clean: str,
        target_page: int,
        *,
        max_walk_steps: int = 3,
    ) -> str | None:
        """Resolve a search page > 1 from cache or by walking forward at most max_walk_steps."""
        q_key = q_clean.lower()
        ver = self.client.origin_version
        cached = self._search_next_cache.get((q_key, target_page), version=ver)
        if cached:
            return cached

        start_page = 1
        current_path = f"/search/?q={quote(q_clean)}"
        for candidate_page in range(target_page - 1, 1, -1):
            candidate_path = self._search_next_cache.get((q_key, candidate_page), version=ver)
            if candidate_path:
                start_page = candidate_page
                current_path = candidate_path
                break

        steps_needed = target_page - start_page
        if steps_needed <= 0 or steps_needed > max_walk_steps:
            return None

        curr_page = start_page
        for _ in range(steps_needed):
            resp = await self.client.get(current_path)
            if resp is None or resp.status_code != 200:
                return None
            tree = LexborHTMLParser(resp.text)
            meta = self._parse_listing_meta(tree, curr_page)
            next_href = meta["next_href"]
            if not next_href:
                return None
            next_p = urlparse(next_href)
            next_rel = next_p.path + (f"?{next_p.query}" if next_p.query else "")
            curr_page += 1
            self._search_next_cache.set(
                (q_key, curr_page),
                next_rel,
                version=self.client.origin_version,
            )
            current_path = next_rel

        return current_path

    async def search_videos(self, query: str, page: int = 1) -> SearchResult:
        q_clean = query.strip()
        shortcut = PORNO365_SHORTCUTS.get(q_clean.lower())
        if shortcut:
            res = await self.browse(path=shortcut, page=page)
            return SearchResult(
                source="porno365",
                base_url=res.get("base_url", self.client.active_origin),
                query=query,
                page=page,
                videos=res["videos"],
                profiles=[],
                has_next=res["has_next"],
                max_page=res["max_page"],
                error=res.get("error"),
            )

        profiles: list[ProfileCard]
        if page == 1:
            search_path = f"/search/?q={quote(q_clean)}"
            v_resp, profiles = await asyncio.gather(
                self.client.get(search_path),
                self.search_models(q_clean),
            )
        else:
            target_path = await self._resolve_search_page_path(q_clean, page)
            if not target_path:
                return SearchResult(
                    source="porno365",
                    query=query,
                    page=page,
                    videos=[],
                    profiles=[],
                    has_next=False,
                    max_page=page - 1,
                )
            v_resp = await self.client.get(target_path)
            profiles = []

        if v_resp is None or v_resp.status_code != 200:
            return SearchResult(
                source="porno365",
                error="Failed to search Porno365",
                query=query,
                page=page,
                videos=[],
                profiles=profiles,
                has_next=False,
            )

        base_url = origin_of(str(v_resp.url)) or self.client.active_origin
        tree = LexborHTMLParser(v_resp.text)

        videos: list[VideoCard] = []
        for node in tree.css("#video-content li.video_block"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                videos.append(item)

        meta = self._parse_listing_meta(tree, page)
        if meta["next_href"]:
            next_p = urlparse(meta["next_href"])
            rel = next_p.path + (f"?{next_p.query}" if next_p.query else "")
            self._search_next_cache.set(
                (q_clean.lower(), page + 1),
                rel,
                version=self.client.origin_version,
            )

        return SearchResult(
            source="porno365",
            base_url=base_url,
            query=query,
            page=page,
            videos=videos,
            profiles=profiles,
            has_next=meta["has_next"],
            max_page=meta["max_page"],
        )

    async def get_video_by_id(self, video_id: str) -> VideoDetail | None:
        clean_id = video_id.strip("/").removeprefix("movie/")
        resp = await self.client.get(f"/movie/{clean_id}")
        if resp is None or resp.status_code != 200:
            return None

        video_page_url = str(resp.url)
        base_url = origin_of(video_page_url) or self.client.active_origin
        html = resp.text
        tree = LexborHTMLParser(html)

        h1 = tree.css_first('h1[itemprop="name"]')
        title = (
            (h1.text(strip=True) if h1 is not None else None)
            or meta_content(tree, 'meta[property="og:title"]')
            or "Untitled"
        )

        raw_img = meta_content(tree, 'meta[property="og:image"]') or ""
        if not raw_img:
            m_jw_img = _JW_IMAGE_RE.search(html)
            if m_jw_img:
                raw_img = m_jw_img.group(1)
        image = abs_url(base_url, raw_img)

        duration: int | None = None
        dur_raw = meta_content(tree, 'meta[property="video:duration"]') or ""
        if dur_raw.isdigit():
            duration = int(dur_raw)
        else:
            duration = parse_iso_duration(meta_content(tree, 'meta[itemprop="duration"]'))

        views_el = tree.css_first('.video-views span[itemprop="interactionCount"]')
        views = views_el.text(strip=True) if views_el is not None else None

        desc_el = tree.css_first(".story_desription")
        description = (
            (desc_el.text(strip=True) if desc_el is not None else None)
            or meta_content(tree, 'meta[property="og:description"]')
            or ""
        )

        actors: list[NamedLink] = []
        for a in tree.css(".video-categories.video-models a.model_link"):
            name = a.text(strip=True)
            href = a.attributes.get("href") or ""
            if name:
                actors.append(NamedLink(name=name, kind="model", path=unquote(urlparse(href).path)))

        categories: list[NamedLink] = []
        for block in tree.css(".video-categories"):
            if "video-models" in (block.attributes.get("class") or ""):
                continue
            for a in block.css("a"):
                name = a.text(strip=True)
                href = a.attributes.get("href") or ""
                if name:
                    categories.append(NamedLink(name=name, path=unquote(urlparse(href).path)))

        tag_links: list[NamedLink] = []
        for a in tree.css(".video-tags a"):
            name = a.text(strip=True).lstrip("#").strip()
            href = a.attributes.get("href") or ""
            if name:
                tag_links.append(NamedLink(name=name, path=unquote(urlparse(href).path)))

        timecodes: list[Timecode] = []
        seen_tc: set[int] = set()
        for tc in tree.css(".comment_text span.seekVideoTo[onclick]"):
            m_sec = _PEREMOTKA_RE.search(tc.attributes.get("onclick") or "")
            if not m_sec:
                continue
            sec = int(m_sec.group(1))
            if sec in seen_tc:
                continue
            seen_tc.add(sec)
            parent_txt = tc.parent.text(strip=True) if tc.parent is not None else ""
            snippet = parent_txt[:70] + ("..." if len(parent_txt) > 70 else "")
            timecodes.append(
                Timecode(
                    seconds=sec,
                    time_text=tc.text(strip=True) or format_duration(sec),
                    label=snippet,
                )
            )

        related: list[VideoCard] = []
        for node in tree.css(".related .related_video"):
            item = self._parse_video_card(node, base_url)
            if item is not None:
                related.append(item)

        upstream_sources = self.extract_stream_sources(html, tree=tree)
        if not upstream_sources:
            return None

        self._stream_cache.set(
            clean_id,
            (upstream_sources, video_page_url),
            version=self.client.origin_version,
        )

        proxy_sources: list[StreamSource] = []
        for idx, src in enumerate(upstream_sources):
            proxy_url = f"/stream/porno365/{clean_id}?q={idx}"
            proxy_sources.append(
                StreamSource(
                    label=src["label"],
                    file=proxy_url,
                    download_file=f"{proxy_url}&download=1",
                )
            )

        return VideoDetail(
            id=clean_id,
            source="porno365",
            title=title,
            image=image,
            description=description,
            views=views,
            duration=duration,
            duration_text=format_duration(duration),
            actors=actors,
            categories=categories,
            tags=[t["name"] for t in tag_links],
            tag_links=tag_links,
            timecodes=timecodes,
            related=related,
            player_url=None,
            stream_url=proxy_sources[0]["file"],
            file_name=f"porno365_{clean_id}",
            sources=proxy_sources,
        )

    async def get_stream_target(
        self,
        video_id: str,
        quality_idx: int = 0,
        force_refresh: bool = False,
    ) -> tuple[str, str] | None:
        clean_id = video_id.strip("/")
        cached: tuple[list[dict[str, str]], str] | None = None
        if not force_refresh:
            cached = self._stream_cache.get(clean_id, version=self.client.origin_version)

        if cached is None:
            details = await self.get_video_by_id(clean_id)
            if details is None:
                return None
            cached = self._stream_cache.get(clean_id, version=self.client.origin_version)
            if cached is None:
                return None

        sources, ref = cached
        if not sources:
            return None
        idx = max(0, min(quality_idx, len(sources) - 1))
        return sources[idx]["upstream_url"], ref


async def test_porno365_origin(
    session: AsyncSession,
    origin: str,
    home_html: str,
    *,
    verify_ssl: bool = False,
) -> tuple[bool, str | None]:
    """Live functional API check on resolved origin to filter out fake clones."""
    tree = LexborHTMLParser(home_html)
    first_id: str | None = None
    for node in tree.css("#video-content li.video_block"):
        card = Porno365Scraper._parse_video_card(node, origin)
        if card is not None:
            first_id = card["id"]
            break

    if not first_id:
        return False, "API test: no /movie/ cards parsed on homepage"

    search_req = session.get(
        f"{origin}/search/?q=%D1%81%D0%B5%D0%BA%D1%81",
        allow_redirects=True,
        verify=verify_ssl,
        timeout=5,
    )
    movie_req = session.get(
        f"{origin}/movie/{first_id}",
        allow_redirects=True,
        verify=verify_ssl,
        timeout=5,
    )
    s_resp, m_resp = await asyncio.gather(search_req, movie_req, return_exceptions=True)

    if isinstance(s_resp, asyncio.CancelledError):
        raise s_resp
    if isinstance(m_resp, asyncio.CancelledError):
        raise m_resp

    if isinstance(s_resp, BaseException) or s_resp.status_code != 200:
        return False, "API test: search endpoint failed"
    s_tree = LexborHTMLParser(s_resp.text)
    search_hits = [
        card
        for node in s_tree.css("#video-content li.video_block")
        if (card := Porno365Scraper._parse_video_card(node, origin)) is not None
    ]
    if not search_hits:
        return False, "API test: search returned 0 Porno365 cards"

    if isinstance(m_resp, BaseException) or m_resp.status_code != 200:
        return False, "API test: video page failed"
    streams = Porno365Scraper.extract_stream_sources(m_resp.text)
    if not streams:
        return False, "API test: no playable MP4 sources extracted"

    return True, None
