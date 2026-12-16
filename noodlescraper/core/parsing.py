"""Pure stateless parsing and URL helper functions."""

from __future__ import annotations

import re
from collections.abc import Mapping
from urllib.parse import urljoin, urlparse

from selectolax.lexbor import LexborHTMLParser, LexborNode

_ISO_DURATION_RE = re.compile(
    r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?",
    re.IGNORECASE,
)
_QUALITY_DIGITS_RE = re.compile(r"\d+")
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def origin_of(url: str) -> str:
    """Return 'scheme://netloc' for a URL, or empty string if missing."""
    parts = urlparse(url)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def normalize_origin(raw: str) -> str:
    """Validate and normalize an http(s) origin (lowercased scheme+host, no trailing slash)."""
    cleaned = raw.strip()
    parts = urlparse(cleaned)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"Invalid origin URL: {raw!r}")

    host = parts.hostname.lower()
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"

    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in origin URL: {raw!r}") from exc

    netloc = f"{host}:{port}" if port is not None else host
    return f"{scheme}://{netloc}"


def abs_url(base_url: str, raw: str | None) -> str:
    """Resolve a possibly relative URL against base_url."""
    if not raw:
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    if not base_url:
        return cleaned
    return urljoin(base_url.rstrip("/") + "/", cleaned)


def parse_duration(text: str | None) -> int | None:
    """Parse a colon-separated duration like '32:20' or '1:30:00' into seconds."""
    if not text:
        return None
    parts = text.strip().split(":")
    if not parts or len(parts) > 3 or not all(part.isdigit() for part in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds


def parse_iso_duration(val: str | None) -> int | None:
    """Parse an ISO-8601 duration like 'PT12M34S' into seconds."""
    if not val:
        return None
    match = _ISO_DURATION_RE.match(val.strip())
    if not match:
        return None
    hours, minutes, secs = (int(group or 0) for group in match.groups())
    total = hours * 3600 + minutes * 60 + secs
    return total or None


def format_duration(seconds: int | None) -> str | None:
    """Format seconds as M:SS, or H:MM:SS once the duration reaches one hour."""
    if not seconds or seconds <= 0:
        return None
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def quality_key(source: Mapping[str, object]) -> int:
    """Extract numeric quality sort key (e.g. 1080 from '1080p HD') from a source mapping."""
    match = _QUALITY_DIGITS_RE.search(str(source.get("label", "")))
    return int(match.group()) if match else 0


def slugify(text: str, default: str = "video") -> str:
    """Convert text into an ASCII lowercase underscore slug."""
    slug = _SLUG_RE.sub("_", text.lower()).strip("_")
    return slug or default


def extract_img_src(
    node: LexborNode,
    base_url: str = "",
    selector: str = "img",
) -> str:
    """Extract an image URL from data-src or src on a matched element."""
    img = node if selector == "img" and node.tag == "img" else node.css_first(selector)
    if img is None:
        return ""
    raw = img.attributes.get("data-src") or img.attributes.get("src") or ""
    return abs_url(base_url, raw)


def direct_text(node: LexborNode) -> str:
    """Extract direct text child nodes joined by spaces, falling back to full text."""
    parts: list[str] = []
    for child in node.iter(include_text=True):
        if child.tag == "-text":
            txt = child.text(deep=True).strip()
            if txt:
                parts.append(txt)
    joined = " ".join(parts).strip()
    return joined or node.text(strip=True)


def meta_content(tree: LexborHTMLParser, selector: str) -> str | None:
    """Return the 'content' attribute of the first matching meta element, or None."""
    tag = tree.css_first(selector)
    if tag is None:
        return None
    return tag.attributes.get("content")
