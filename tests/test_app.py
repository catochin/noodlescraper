"""Comprehensive unit and integration tests for NoodleScraper."""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient
from selectolax.lexbor import LexborHTMLParser

from noodlescraper.app import create_app
from noodlescraper.config import Settings
from noodlescraper.core.http_client import TTLCache
from noodlescraper.core.mirrors import (
    MirrorManager,
    MirrorNotFoundError,
    MirrorUnavailableError,
)
from noodlescraper.core.parsing import (
    abs_url,
    direct_text,
    extract_img_src,
    format_duration,
    meta_content,
    normalize_origin,
    origin_of,
    parse_duration,
    parse_iso_duration,
    quality_key,
    slugify,
)
from noodlescraper.core.proxy import (
    is_safe_stream_url,
    safe_content_type,
    validate_range_header,
)
from noodlescraper.models import (
    MirrorEntry,
    SearchResult,
    SourceName,
    VideoCard,
    VideoDetail,
)
from noodlescraper.scrapers.porno365 import Porno365Scraper
from noodlescraper.scrapers.unified import UnifiedScraper


def _make_mirror(
    domain: str,
    *,
    origin: str | None = None,
    alive: bool = True,
    api_verified: bool = True,
    status: int | None = 200,
    latency_ms: float = 100.0,
    error: str | None = None,
) -> MirrorEntry:
    return MirrorEntry(
        domain=domain,
        origin=origin or f"https://{domain}",
        alive=alive,
        api_verified=api_verified if alive else False,
        status=status if alive else None,
        latency_ms=latency_ms,
        error=error if not alive else None,
    )


def _new_manager(
    tmp_path: Path,
    mirrors: list[MirrorEntry] | None = None,
    *,
    cache_name: str = "mirrors.json",
    dead_retry_cooldown_seconds: float = 30.0,
) -> MirrorManager:
    mgr = MirrorManager(
        source_key="studentki",
        site_name="Sex-Studentki",
        search_query="sex-studentki",
        fallback_domains=["m1.example.com", "m2.example.com"],
        cache_file=tmp_path / cache_name,
        validator=lambda status, html: status == 200,
        dead_retry_cooldown_seconds=dead_retry_cooldown_seconds,
    )
    if mirrors is not None:
        mgr.mirrors = cast(list[MirrorEntry], [dict(m) for m in mirrors])
        mgr.last_checked = 1_700_000_000.0
        mgr.discovery_source = "bing"
        mgr._recompute_active_origin()
    return mgr


# ---------------------------------------------------------------------------
# 1. MirrorManager tests
# ---------------------------------------------------------------------------


class TestMirrorManager:
    def test_select_by_origin_and_domain(self, tmp_path: Path) -> None:
        m1 = _make_mirror("m1.example.com", latency_ms=50.0)
        m2 = _make_mirror("m2.example.com", latency_ms=120.0)
        mgr = _new_manager(tmp_path, [m1, m2])

        snap0 = mgr.snapshot()
        assert snap0["selection_mode"] == "auto"
        assert snap0["active_url"] == "https://m1.example.com"
        assert snap0["selected_url"] is None
        assert snap0["has_multiple_mirrors"] is True
        assert snap0["mirrors"][0].get("is_fastest") is True
        assert snap0["mirrors"][0].get("is_active") is True
        assert snap0["mirrors"][0].get("is_selected") is False

        # Select second mirror by full origin (with trailing slash & uppercase)
        v_before = mgr.origin_version
        snap1 = mgr.select_mirror("HTTPS://M2.EXAMPLE.COM/")
        assert snap1["selection_mode"] == "manual"
        assert snap1["selected_url"] == "https://m2.example.com"
        assert snap1["active_url"] == "https://m2.example.com"
        assert snap1["best_origin"] == "https://m2.example.com"
        assert snap1["failover_active"] is False
        assert mgr.origin_version == v_before + 1

        by_origin = {m["origin"]: m for m in snap1["mirrors"]}
        assert by_origin["https://m2.example.com"].get("is_selected") is True
        assert by_origin["https://m2.example.com"].get("is_active") is True
        assert by_origin["https://m1.example.com"].get("is_selected") is False
        assert by_origin["https://m1.example.com"].get("is_active") is False
        assert by_origin["https://m1.example.com"].get("is_fastest") is True

        # Select first mirror by bare domain (with www. prefix)
        snap2 = mgr.select_mirror("www.m1.example.com")
        assert snap2["selection_mode"] == "manual"
        assert snap2["selected_url"] == "https://m1.example.com"
        assert snap2["active_url"] == "https://m1.example.com"

    def test_select_not_found_and_unavailable_errors(self, tmp_path: Path) -> None:
        m1 = _make_mirror("m1.example.com", latency_ms=50.0, alive=True)
        m_dead = _make_mirror("dead.example.com", latency_ms=999.0, alive=False, error="Timeout")
        mgr = _new_manager(tmp_path, [m1, m_dead])

        with pytest.raises(MirrorNotFoundError):
            mgr.select_mirror("https://unknown.example.com")

        with pytest.raises(MirrorNotFoundError):
            mgr.select_mirror("   ")

        with pytest.raises(MirrorNotFoundError):
            mgr.select_mirror("ftp://m1.example.com")

        with pytest.raises(MirrorUnavailableError):
            mgr.select_mirror("https://dead.example.com")

        with pytest.raises(MirrorUnavailableError):
            mgr.select_mirror("dead.example.com")

    def test_reset_to_auto(self, tmp_path: Path) -> None:
        m1 = _make_mirror("m1.example.com", latency_ms=40.0)
        m2 = _make_mirror("m2.example.com", latency_ms=180.0)
        mgr = _new_manager(tmp_path, [m1, m2])

        mgr.select_mirror("https://m2.example.com")
        assert mgr.best_origin == "https://m2.example.com"
        v_before = mgr.origin_version

        snap = mgr.reset_to_auto()
        assert snap["selection_mode"] == "auto"
        assert snap["selected_url"] is None
        assert snap["active_url"] == "https://m1.example.com"
        assert snap["failover_active"] is False
        assert snap["failover_reason"] is None
        assert mgr.origin_version == v_before + 1

    def test_soft_failover_preserves_manual_pin(self, tmp_path: Path) -> None:
        m1 = _make_mirror("m1.example.com", latency_ms=40.0)
        m2 = _make_mirror("m2.example.com", latency_ms=110.0)
        mgr = _new_manager(tmp_path, [m1, m2])

        mgr.select_mirror("https://m2.example.com")
        next_origin = mgr.promote_next("https://m2.example.com")

        assert next_origin == "https://m1.example.com"
        assert mgr.selection_mode == "manual"
        assert mgr.pinned_url == "https://m2.example.com"
        assert mgr.best_origin == "https://m1.example.com"
        assert mgr.failover_active is True
        assert mgr.failover_reason is not None

        snap = mgr.snapshot()
        assert snap["selection_mode"] == "manual"
        assert snap["selected_url"] == "https://m2.example.com"
        assert snap["active_url"] == "https://m1.example.com"
        assert snap["failover_active"] is True

        # Failing the last remaining mirror returns None
        none_left = mgr.promote_next("https://m1.example.com")
        assert none_left is None
        assert mgr.failover_active is False

    def test_persistence_across_restart_hydrate_from_cache(self, tmp_path: Path) -> None:
        cache_file = tmp_path / "persist.json"
        m1 = _make_mirror("m1.example.com", latency_ms=40.0)
        m2 = _make_mirror("m2.example.com", latency_ms=110.0)
        mgr1 = _new_manager(tmp_path, [m1, m2], cache_name="persist.json")

        mgr1.select_mirror("https://m2.example.com")
        assert cache_file.exists()

        saved = json.loads(cache_file.read_text(encoding="utf-8"))
        assert saved["selection_mode"] == "manual"
        assert saved["pinned_url"] == "https://m2.example.com"

        # Simulate restart by creating a brand-new MirrorManager using the same cache file
        mgr2 = MirrorManager(
            source_key="studentki",
            site_name="Sex-Studentki",
            search_query="sex-studentki",
            fallback_domains=["m1.example.com", "m2.example.com"],
            cache_file=cache_file,
            validator=lambda status, html: status == 200,
        )
        assert mgr2.selection_mode == "manual"
        assert mgr2.pinned_url == "https://m2.example.com"
        assert mgr2.best_origin == "https://m2.example.com"
        assert mgr2.failover_active is False
        assert mgr2.snapshot()["has_multiple_mirrors"] is True

    def test_single_and_empty_mirrors_has_multiple_false(self, tmp_path: Path) -> None:
        # Empty mirrors
        mgr_empty = _new_manager(tmp_path, None, cache_name="empty.json")
        snap_empty = mgr_empty.snapshot()
        assert snap_empty["total_count"] == 0
        assert snap_empty["alive_count"] == 0
        assert snap_empty["has_multiple_mirrors"] is False

        # Single alive mirror
        mgr_one = _new_manager(
            tmp_path,
            [_make_mirror("only.example.com", latency_ms=70.0)],
            cache_name="one.json",
        )
        assert mgr_one.snapshot()["has_multiple_mirrors"] is False

        # One alive + one dead mirror -> still not multiple selectable mirrors
        mgr_one_alive = _new_manager(
            tmp_path,
            [
                _make_mirror("only.example.com", latency_ms=70.0, alive=True),
                _make_mirror("dead.example.com", latency_ms=999.0, alive=False),
            ],
            cache_name="one_alive.json",
        )
        snap = mgr_one_alive.snapshot()
        assert snap["total_count"] == 2
        assert snap["alive_count"] == 1
        assert snap["has_multiple_mirrors"] is False

    def test_ensure_ready_all_dead_triggers_refresh_and_respects_cooldown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mono = [100.0]
        monkeypatch.setattr("noodlescraper.core.mirrors.time.monotonic", lambda: mono[0])

        dead1 = _make_mirror("dead1.example.com", alive=False, error="Timeout")
        dead2 = _make_mirror("dead2.example.com", alive=False, error="HTTP 503")
        mgr = _new_manager(
            tmp_path,
            [dead1, dead2],
            cache_name="all_dead.json",
            dead_retry_cooldown_seconds=30.0,
        )
        # Mark last_checked as fresh (well within cache_ttl_seconds=600)
        mgr.last_checked = time.time()

        refresh_mock = AsyncMock(return_value=mgr.mirrors)
        monkeypatch.setattr(mgr, "refresh", refresh_mock)

        # First call when all mirrors are dead must force-refresh immediately
        asyncio.run(mgr.ensure_ready())
        refresh_mock.assert_awaited_once_with(force=True)

        # Immediate second call within cooldown must NOT re-trigger refresh
        mono[0] += 5.0
        asyncio.run(mgr.ensure_ready())
        assert refresh_mock.await_count == 1

        # Once cooldown elapses, ensure_ready retries refresh(force=True)
        mono[0] += 30.0
        asyncio.run(mgr.ensure_ready())
        assert refresh_mock.await_count == 2


# ---------------------------------------------------------------------------
# 2. Core helpers & security tests (parsing, TTLCache, proxy)
# ---------------------------------------------------------------------------


class TestParsingHelpers:
    def test_origin_and_normalize_origin(self) -> None:
        assert origin_of("https://Example.COM/path?a=1") == "https://Example.COM"
        assert origin_of("/relative/path") == ""

        assert normalize_origin("  HTTPS://Example.COM:8443/foo  ") == "https://example.com:8443"
        assert normalize_origin("http://[::1]:8080/x") == "http://[::1]:8080"

        for bad in (
            "",
            "ftp://example.com",
            "javascript:alert(1)",
            "example.com",
            "http://host:99999",
        ):
            with pytest.raises(ValueError):
                normalize_origin(bad)

    def test_abs_url(self) -> None:
        assert abs_url("https://site.test", "/vid/1") == "https://site.test/vid/1"
        assert abs_url("https://site.test/", "https://cdn.test/a.jpg") == "https://cdn.test/a.jpg"
        assert abs_url("https://site.test", None) == ""
        assert abs_url("", "/x") == "/x"

    def test_durations_quality_and_slugify(self) -> None:
        assert parse_duration("32:20") == 1940
        assert parse_duration("1:02:03") == 3723
        assert parse_duration("invalid") is None
        assert parse_duration(None) is None

        assert parse_iso_duration("PT12M34S") == 754
        assert parse_iso_duration("pt1h2m3s") == 3723
        assert parse_iso_duration("PT0S") is None
        assert parse_iso_duration("bad") is None

        assert format_duration(754) == "12:34"
        assert format_duration(3723) == "1:02:03"
        assert format_duration(0) is None
        assert format_duration(-5) is None

        assert quality_key({"label": "1080p HD"}) == 1080
        assert quality_key({"label": "SD"}) == 0

        assert slugify("Hello, World! 4K") == "hello_world_4k"
        assert slugify("!!!", default="fallback") == "fallback"

    def test_html_helpers(self) -> None:
        tree = LexborHTMLParser(
            '<html><head><meta property="og:title" content="Demo Title"></head>'
            '<body><div class="card">Direct <span>Nested</span> Text'
            '<img data-src="/thumbs/1.jpg" src="/fallback.jpg"></div></body></html>'
        )
        card = tree.css_first(".card")
        assert card is not None
        assert extract_img_src(card, "https://site.test") == "https://site.test/thumbs/1.jpg"
        assert direct_text(card) == "Direct Text"
        assert meta_content(tree, 'meta[property="og:title"]') == "Demo Title"
        assert meta_content(tree, 'meta[name="missing"]') is None


class TestTTLCache:
    def test_version_invalidation_ttl_and_lru_eviction(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        now = [1000.0]
        monkeypatch.setattr("noodlescraper.core.http_client.time.monotonic", lambda: now[0])

        cache: TTLCache[str] = TTLCache(max_size=2, ttl_seconds=60.0)
        cache.set("a", "val_a", version=1)
        cache.set("b", "val_b", version=1)

        # Touch "a" so "b" becomes least-recently-used
        assert cache.get("a", version=1) == "val_a"

        # Adding "c" must evict "b", keeping "a" and "c"
        cache.set("c", "val_c", version=1)
        assert len(cache) == 2
        assert cache.get("b", version=1) is None
        assert cache.get("a", version=1) == "val_a"
        assert cache.get("c", version=1) == "val_c"

        # Version mismatch invalidates and removes entry
        assert cache.get("a", version=2) is None
        assert cache.get("a", version=1) is None

        # TTL expiry
        now[0] += 61.0
        assert cache.get("c", version=1) is None

        # Clear works
        cache.set("d", "val_d", version=2)
        cache.clear()
        assert len(cache) == 0


class TestProxySecurity:
    @pytest.mark.parametrize(
        ("header", "expected"),
        [
            ("bytes=0-1023", "bytes=0-1023"),
            ("bytes=500-", "bytes=500-"),
            ("bytes=-500", "bytes=-500"),
            ("  bytes=0-0  ", "bytes=0-0"),
            (None, None),
            ("", None),
            ("bytes=-", None),
            ("bytes=0-10, 20-30", None),
            ("items=0-10", None),
            ("bytes=abc-def", None),
        ],
    )
    def test_validate_range_header(self, header: str | None, expected: str | None) -> None:
        assert validate_range_header(header) == expected

    @pytest.mark.parametrize(
        ("url", "expected"),
        [
            ("https://cdn.example.com/video.mp4", True),
            ("http://93.184.216.34/stream.mp4", True),
            ("file:///etc/passwd", False),
            ("ftp://cdn.example.com/v.mp4", False),
            ("http://localhost/video.mp4", False),
            ("http://localhost.localdomain/video.mp4", False),
            ("http://sub.localhost/video.mp4", False),
            ("http://printer.local/video.mp4", False),
            ("http://metadata.internal/latest", False),
            ("http://127.0.0.1/video.mp4", False),
            ("http://10.0.0.5/video.mp4", False),
            ("http://172.16.0.1/video.mp4", False),
            ("http://192.168.1.10/video.mp4", False),
            ("http://169.254.169.254/latest/meta-data/", False),
            ("http://0.0.0.0/video.mp4", False),
            ("http://[::1]/video.mp4", False),
            ("http://[fe80::1]/video.mp4", False),
            ("http://[fc00::1]/video.mp4", False),
        ],
    )
    def test_is_safe_stream_url(self, url: str, expected: bool) -> None:
        assert is_safe_stream_url(url) is expected

    @pytest.mark.parametrize(
        ("raw", "download", "expected"),
        [
            ("video/mp4", False, "video/mp4"),
            ("video/webm; codecs=vp9", False, "video/webm"),
            ("application/octet-stream", False, "application/octet-stream"),
            ("text/html; charset=utf-8", False, "application/octet-stream"),
            ("image/svg+xml", False, "application/octet-stream"),
            (None, False, "application/octet-stream"),
            ("video/mp4", True, "application/octet-stream"),
        ],
    )
    def test_safe_content_type(self, raw: str | None, download: bool, expected: str) -> None:
        assert safe_content_type(raw, download=download) == expected


# ---------------------------------------------------------------------------
# 3. Search Pagination & Porno365 Walk-Forward tests
# ---------------------------------------------------------------------------


def _sample_video_card(source: SourceName = "studentki", vid: str = "123") -> VideoCard:
    return VideoCard(
        id=vid,
        source=source,
        title="Sample Video Title",
        image="https://cdn.example.com/thumb.jpg",
        duration=600,
        duration_text="10:00",
        views="1.2K",
        models=[],
        url=f"https://s1.example.com/video/{vid}",
    )


def _sample_video_detail(source: SourceName = "studentki", vid: str = "123") -> VideoDetail:
    return VideoDetail(
        id=vid,
        source=source,
        title="Sample Video Detail",
        description="Test description",
        image="https://cdn.example.com/thumb.jpg",
        duration=600,
        duration_text="10:00",
        views="1.2K",
        tags=["test"],
        actors=[],
        timecodes=[],
        sources=[{"label": "1080p", "file": f"/stream/{source}/{vid}", "type": "video/mp4"}],
        stream_url=f"/stream/{source}/{vid}",
        player_url=None,
        file_name=f"{source}_{vid}.mp4",
        related=[],
    )


class TestSearchPaginationAndWalkForward:
    def test_build_search_envelope_caps_porno365_max_page(self) -> None:
        env_has_next = UnifiedScraper._build_search_envelope(
            source="porno365",
            query="test",
            page=1,
            videos=[_sample_video_card("porno365", "456")],
            profiles=[],
            counts={"noodle": 0, "studentki": 0, "porno365": 1},
            errors={},
            error=None,
            has_next=True,
        )
        assert env_has_next["max_page"] == 2

        env_no_next = UnifiedScraper._build_search_envelope(
            source="porno365",
            query="test",
            page=2,
            videos=[_sample_video_card("porno365", "456")],
            profiles=[],
            counts={"noodle": 0, "studentki": 0, "porno365": 1},
            errors={},
            error=None,
            has_next=False,
        )
        assert env_no_next["max_page"] == 2

    def test_unified_search_porno365_max_page_cap(self, tmp_path: Path) -> None:
        scraper = UnifiedScraper(Settings(cache_dir=tmp_path))
        try:
            scraper.porno365.search_videos = AsyncMock(  # type: ignore[method-assign]
                return_value=SearchResult(
                    source="porno365",
                    query="test",
                    page=1,
                    videos=[_sample_video_card("porno365", "456")],
                    profiles=[],
                    has_next=True,
                )
            )
            res_next = asyncio.run(scraper.search("test", page=1, source="porno365"))
            assert res_next["max_page"] == 2

            scraper.porno365.search_videos = AsyncMock(  # type: ignore[method-assign]
                return_value=SearchResult(
                    source="porno365",
                    query="test",
                    page=1,
                    videos=[_sample_video_card("porno365", "456")],
                    profiles=[],
                    has_next=False,
                )
            )
            res_end = asyncio.run(scraper.search("test", page=1, source="porno365"))
            assert res_end["max_page"] == 1
        finally:
            asyncio.run(scraper.close())

    def test_porno365_resolve_search_page_path_walk_forward(self, tmp_path: Path) -> None:
        mgr = _new_manager(
            tmp_path,
            [_make_mirror("p1.example.com", latency_ms=50.0)],
            cache_name="p365.json",
        )
        p365 = Porno365Scraper(mgr)

        pages = {
            "/search/?q=test": (
                '<div class="navigation">'
                '<a class="next_link" href="/search/?q=test&p=2">Next</a>'
                "</div>"
            ),
            "/search/?q=test&p=2": (
                '<div class="navigation">'
                '<a class="next_link" href="/search/?q=test&p=3">Next</a>'
                "</div>"
            ),
        }

        async def _fake_get(path: str, **_kwargs: Any) -> Any:
            html = pages.get(path)
            if html is None:
                return None
            return SimpleNamespace(status_code=200, text=html, url=f"https://p1.example.com{path}")

        get_mock = AsyncMock(side_effect=_fake_get)
        p365.client.get = get_mock  # type: ignore[method-assign]

        try:
            # Cold walk from page 1 -> page 2 -> page 3
            resolved = asyncio.run(p365._resolve_search_page_path("test", 3))
            assert resolved == "/search/?q=test&p=3"
            assert get_mock.await_count == 2

            # Cached page 3 hit requires 0 network calls
            resolved_cached = asyncio.run(p365._resolve_search_page_path("test", 3))
            assert resolved_cached == "/search/?q=test&p=3"
            assert get_mock.await_count == 2

            # Starting from cached page 2 walks only 1 step to resolve page 3
            p365._search_next_cache.clear()
            p365._search_next_cache.set(
                ("test", 2), "/search/?q=test&p=2", version=p365.client.origin_version
            )
            get_mock.reset_mock()
            resolved_from_p2 = asyncio.run(p365._resolve_search_page_path("test", 3))
            assert resolved_from_p2 == "/search/?q=test&p=3"
            get_mock.assert_awaited_once_with("/search/?q=test&p=2")

            # Exceeding max_walk_steps returns None without fetching
            p365._search_next_cache.clear()
            get_mock.reset_mock()
            too_far = asyncio.run(p365._resolve_search_page_path("test", 6, max_walk_steps=3))
            assert too_far is None
            assert get_mock.await_count == 0
        finally:
            asyncio.run(p365.close())


# ---------------------------------------------------------------------------
# 4 & 5. FastAPI API & SSR HTML Route tests
# ---------------------------------------------------------------------------


@pytest.fixture
def test_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setenv("NOODLESCRAPER_DISABLE_BG_REFRESH", "1")
    settings = Settings(cache_dir=tmp_path)
    application = create_app(settings=settings)

    with TestClient(application) as client:
        scraper = application.state.scraper

        # Seed deterministic mirrors (multiple alive for studentki, single for porno365)
        scraper.studentki_mirrors.mirrors = [
            _make_mirror("s1.example.com", latency_ms=45.0, alive=True),
            _make_mirror("s2.example.com", latency_ms=130.0, alive=True),
            _make_mirror("s-dead.example.com", latency_ms=999.0, alive=False, error="HTTP 503"),
        ]
        scraper.studentki_mirrors.last_checked = 1_700_000_000.0
        scraper.studentki_mirrors.discovery_source = "bing"
        scraper.studentki_mirrors._recompute_active_origin()

        scraper.porno365_mirrors.mirrors = [
            _make_mirror("p1.example.com", latency_ms=80.0, alive=True),
        ]
        scraper.porno365_mirrors.last_checked = 1_700_000_000.0
        scraper.porno365_mirrors.discovery_source = "bing"
        scraper.porno365_mirrors._recompute_active_origin()

        # Mock all external network operations
        scraper.noodle.ping = AsyncMock(
            return_value={
                "source": "noodle",
                "site": "NoodleMagazine",
                "origin": "https://noodlemagazine.com",
                "alive": True,
                "status": 200,
                "latency_ms": 55.0,
                "selection_mode": "fixed",
                "selected_url": None,
                "has_multiple_mirrors": False,
                "supports_selection": False,
            }
        )
        scraper.get_home_data = AsyncMock(
            return_value={
                "categories": [{"name": "Test Cat", "path": "/videos", "count": "10"}],
                "studentki_latest": [_sample_video_card("studentki", "123")],
                "porno365_latest": [_sample_video_card("porno365", "456")],
            }
        )

        async def _fake_search(
            query: str,
            page: int = 1,
            source: str = "all",
            with_sources: bool = False,
        ) -> dict[str, Any]:
            if source == "porno365":
                return UnifiedScraper._build_search_envelope(
                    source="porno365",
                    query=query,
                    page=page,
                    videos=[_sample_video_card("porno365", "456")],
                    profiles=[],
                    counts={"noodle": 0, "studentki": 0, "porno365": 1},
                    errors={},
                    error=None,
                    has_next=True,
                )
            return UnifiedScraper._build_search_envelope(
                source=source,
                query=query,
                page=page,
                videos=[_sample_video_card("studentki", "123")],
                profiles=[],
                counts={"noodle": 0, "studentki": 1, "porno365": 0},
                errors={},
                error=None,
                has_next=False,
            )

        scraper.search = AsyncMock(side_effect=_fake_search)
        scraper.browse = AsyncMock(
            return_value={
                "source": "studentki",
                "title": "Videos",
                "path": "/videos",
                "page": 1,
                "videos": [_sample_video_card("studentki", "123")],
                "profiles": [],
                "filters": [],
                "sort_links": [],
                "has_next": False,
                "max_page": 1,
                "error": None,
            }
        )

        async def _fake_get_video(source: str, video_id: str) -> VideoDetail | None:
            if source == "studentki" and video_id == "123":
                return _sample_video_detail("studentki", "123")
            return None

        scraper.get_video = AsyncMock(side_effect=_fake_get_video)
        scraper.get_video_auto = AsyncMock(return_value=None)

        yield client, scraper


class TestApiRoutes:
    def test_health(self, test_client: tuple[TestClient, Any]) -> None:
        client, _ = test_client
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert set(data["sources"]) == {"noodle", "studentki", "porno365"}
        assert "studentki" in data["mirrors"]
        assert "porno365" in data["mirrors"]

    def test_get_api_mirrors(self, test_client: tuple[TestClient, Any]) -> None:
        client, _ = test_client
        resp = client.get("/api/mirrors")
        assert resp.status_code == 200
        data = resp.json()
        assert data["any_multiple_mirrors"] is True
        assert data["studentki"]["has_multiple_mirrors"] is True
        assert data["studentki"]["selection_mode"] == "auto"
        assert data["studentki"]["active_url"] == "https://s1.example.com"
        assert data["porno365"]["has_multiple_mirrors"] is False
        assert data["noodle"]["alive"] is True

    def test_select_and_auto_mirror_endpoints(self, test_client: tuple[TestClient, Any]) -> None:
        client, _ = test_client

        # 200: select second alive mirror
        resp = client.post(
            "/api/mirrors/select",
            json={"source": "studentki", "url": "https://s2.example.com"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert body["source"] == "studentki"
        assert body["snapshot"]["selection_mode"] == "manual"
        assert body["snapshot"]["selected_url"] == "https://s2.example.com"
        assert body["snapshot"]["active_url"] == "https://s2.example.com"

        # 400: unsupported source (noodle & unknown)
        resp_noodle = client.post(
            "/api/mirrors/select",
            json={"source": "noodle", "url": "https://noodlemagazine.com"},
        )
        assert resp_noodle.status_code == 400

        resp_unknown = client.post(
            "/api/mirrors/select",
            json={"source": "invalid", "url": "https://s1.example.com"},
        )
        assert resp_unknown.status_code == 400

        # 404: mirror URL not discovered
        resp_404 = client.post(
            "/api/mirrors/select",
            json={"source": "studentki", "url": "https://evil.example.com"},
        )
        assert resp_404.status_code == 404

        # 409: dead mirror
        resp_409 = client.post(
            "/api/mirrors/select",
            json={"source": "studentki", "url": "https://s-dead.example.com"},
        )
        assert resp_409.status_code == 409

        # 200: reset to auto
        resp_auto = client.post("/api/mirrors/auto", json={"source": "studentki"})
        assert resp_auto.status_code == 200
        auto_body = resp_auto.json()
        assert auto_body["ok"] is True
        assert auto_body["snapshot"]["selection_mode"] == "auto"
        assert auto_body["snapshot"]["selected_url"] is None
        assert auto_body["snapshot"]["active_url"] == "https://s1.example.com"

        # 400: auto with invalid source
        resp_auto_bad = client.post("/api/mirrors/auto", json={"source": "noodle"})
        assert resp_auto_bad.status_code == 400

    def test_search_browse_video_and_validation(self, test_client: tuple[TestClient, Any]) -> None:
        client, _ = test_client

        # Search 200 & 400
        r_search = client.get("/api/search", params={"q": "test", "source": "all"})
        assert r_search.status_code == 200
        assert r_search.json()["query"] == "test"

        r_search_empty = client.get("/api/search")
        assert r_search_empty.status_code == 400

        # Browse 200 & 400 path traversal
        r_browse = client.get("/api/browse", params={"source": "studentki", "path": "/videos"})
        assert r_browse.status_code == 200
        assert r_browse.json()["path"] == "/videos"

        r_browse_trav = client.get(
            "/api/browse", params={"source": "studentki", "path": "/../etc/passwd"}
        )
        assert r_browse_trav.status_code == 400

        r_browse_rel = client.get("/api/browse", params={"source": "studentki", "path": "videos"})
        assert r_browse_rel.status_code == 400

        # Video 200, 404, 400 validation
        r_vid = client.get("/api/video/studentki/123")
        assert r_vid.status_code == 200
        assert r_vid.json()["id"] == "123"

        r_vid_missing = client.get("/api/video/studentki/999")
        assert r_vid_missing.status_code == 404

        r_vid_bad_src = client.get("/api/video/unknown/123")
        assert r_vid_bad_src.status_code == 400

        r_vid_bad_id = client.get("/api/video/studentki/bad!id$here")
        assert r_vid_bad_id.status_code == 400

        r_vid_trav = client.get("/api/video/studentki/..secret")
        assert r_vid_trav.status_code == 400


class TestSsrWebRoutes:
    def test_ssr_routes_with_multiple_mirrors_show_switcher_and_video_card_fields(
        self, test_client: tuple[TestClient, Any]
    ) -> None:
        client, _ = test_client

        card_pages = ("/", "/search?q=test", "/browse?source=studentki")
        for path in (*card_pages, "/video/studentki/123", "/mirrors"):
            resp = client.get(path)
            assert resp.status_code == 200, f"Unexpected status on {path}: {resp.status_code}"
            assert "text/html" in resp.headers.get("content-type", "")
            assert 'class="mirror-switcher"' in resp.text, (
                f"Expected .mirror-switcher in header on {path}"
            )
            if path in card_pages:
                assert "https://cdn.example.com/thumb.jpg" in resp.text
                assert "10:00" in resp.text
                assert "No preview" not in resp.text

        # Porno365 search page 1 must cap pagination and NOT render page=3
        r_p365 = client.get("/search", params={"q": "test", "source": "porno365"})
        assert r_p365.status_code == 200
        assert "https://cdn.example.com/thumb.jpg" in r_p365.text
        assert "10:00" in r_p365.text
        assert "No preview" not in r_p365.text
        assert "page=2" in r_p365.text
        assert "page=3" not in r_p365.text

        # 404 error page on unknown route & missing video
        r_404 = client.get("/nonexistent-route-xyz")
        assert r_404.status_code == 404
        assert "text/html" in r_404.headers.get("content-type", "")

        r_vid_404 = client.get("/video/studentki/999")
        assert r_vid_404.status_code == 404
        assert "Video not found" in r_vid_404.text

    def test_ssr_omits_mirror_switcher_when_no_multiple_mirrors(
        self, test_client: tuple[TestClient, Any]
    ) -> None:
        client, scraper = test_client

        # Reduce studentki to a single alive mirror so any_multiple_mirrors is False
        scraper.studentki_mirrors.mirrors = [
            _make_mirror("s1.example.com", latency_ms=45.0, alive=True),
        ]
        scraper.studentki_mirrors._recompute_active_origin()

        for path in ("/", "/mirrors"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert 'class="mirror-switcher"' not in resp.text, (
                f"Did not expect .mirror-switcher when any_multiple_mirrors=False on {path}"
            )
