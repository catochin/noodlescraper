"""Shared TypedDict schemas and Protocol contracts for NoodleScraper."""

from __future__ import annotations

from typing import Literal, NotRequired, Protocol, TypedDict

SourceName = Literal["noodle", "studentki", "porno365"]
SelectionMode = Literal["auto", "manual"]


class StreamSource(TypedDict):
    label: str
    file: str
    download_file: NotRequired[str]
    type: NotRequired[str]
    upstream_url: NotRequired[str]


class NamedLink(TypedDict):
    name: str
    path: str
    kind: NotRequired[str]
    count: NotRequired[str | None]
    image: NotRequired[str]


class Timecode(TypedDict):
    seconds: int
    time_text: str | None
    label: str


class VideoCard(TypedDict):
    id: str
    source: SourceName
    title: str
    image: str
    duration: int | None
    duration_text: str | None
    views: str | None
    models: list[str]
    numeric_id: NotRequired[str | None]
    rating: NotRequired[str | None]
    url: NotRequired[str]
    sources: NotRequired[list[StreamSource]]
    tags: NotRequired[list[str]]
    player_url: NotRequired[str | None]


class ProfileCard(TypedDict):
    name: str
    path: str
    count: str | None
    image: str
    source: NotRequired[SourceName]
    views: NotRequired[str | None]
    eng_name: NotRequired[str]


class VideoDetail(TypedDict):
    id: str
    source: SourceName
    title: str
    image: str
    duration: int | None
    duration_text: str | None
    sources: list[StreamSource]
    tags: list[str]
    actors: list[NamedLink]
    timecodes: list[Timecode]
    related: list[VideoCard]
    player_url: str | None
    file_name: str
    description: NotRequired[str]
    views: NotRequired[str | None]
    categories: NotRequired[list[NamedLink]]
    tag_links: NotRequired[list[NamedLink]]
    stream_url: NotRequired[str]
    upstream_stream_url: NotRequired[str]
    comments: NotRequired[list[dict[str, object]]]


class SortLink(TypedDict):
    label: str
    path: str
    f: str
    selected: bool


class FilterOption(TypedDict):
    label: str
    path: str
    f: str
    count: str | None
    selected: bool
    is_category: bool


class SearchResult(TypedDict):
    source: SourceName | Literal["all"]
    query: str
    page: int
    videos: list[VideoCard]
    has_next: bool
    base_url: NotRequired[str]
    profiles: NotRequired[list[ProfileCard]]
    max_page: NotRequired[int]
    counts: NotRequired[dict[str, int]]
    errors: NotRequired[dict[str, str]]
    error: NotRequired[str | None]


class BrowseResult(TypedDict):
    source: SourceName
    path: str
    f: str
    page: int
    videos: list[VideoCard]
    filters: list[FilterOption]
    sort_links: list[SortLink]
    has_next: bool
    max_page: int
    base_url: NotRequired[str]
    models_grid: NotRequired[list[ProfileCard]]
    description: NotRequired[str]
    page_title: NotRequired[str]
    next_href: NotRequired[str]
    error: NotRequired[str | None]


class MirrorEntry(TypedDict):
    domain: str
    origin: str
    alive: bool
    api_verified: bool
    status: int | None
    latency_ms: float
    error: str | None
    is_selected: NotRequired[bool]
    is_active: NotRequired[bool]
    is_fastest: NotRequired[bool]


class MirrorSnapshot(TypedDict):
    source: str
    site: str
    best_origin: str
    active_url: str
    selection_mode: SelectionMode
    selected_url: str | None
    failover_active: bool
    failover_reason: str | None
    has_multiple_mirrors: bool
    selectable_count: int
    discovery_source: str
    last_checked: float
    last_error: str | None
    refreshing: bool
    alive_count: int
    total_count: int
    mirrors: list[MirrorEntry]


class MirrorBadge(TypedDict):
    source: str
    site: str
    domain: str
    active_url: str
    latency_ms: float | None
    alive: int
    total: int
    selection_mode: SelectionMode
    selected_url: str | None
    failover_active: bool
    has_multiple_mirrors: bool
    mirrors: list[MirrorEntry]


class MirrorProvider(Protocol):
    best_origin: str
    selection_mode: SelectionMode
    origin_version: int

    @property
    def active_origin(self) -> str: ...

    async def ensure_ready(self) -> str: ...

    def candidate_origins(self) -> list[str]: ...

    def report_failure(self, origin: str) -> str | None: ...

    def promote_next(self, failed_origin: str) -> str | None: ...
