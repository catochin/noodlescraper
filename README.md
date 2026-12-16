# NoodleScraper

Triple-aggregator async video search, player, stream proxy, and multi-mirror health monitor built on FastAPI, `curl-cffi`, and `selectolax` (Lexbor), styled with a dark rose interface.

![Python](https://img.shields.io/badge/Python-3.11+-blue?style=flat-square&logo=python)
![FastAPI](https://img.shields.io/badge/FastAPI-green?style=flat-square&logo=fastapi)
![License](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)

## Features

- Triple-source search (`all`, `noodle`, `studentki`, `porno365`) with per-source counts, 1-indexed pagination, bounded walk-forward pagination for Porno365, and interleaved results
- Automatic mirror discovery via Bing SERP, concurrent latency probing, live API verification, atomic JSON caching, soft runtime failover, and fast dead-mirror retry recovery:
  - **Sex-Studentki**: strict HTTPS mirror ranking (`.mirror_cache.json`)
  - **Porno365**: configurable SSL verification with HTTP fallback and redirect target resolution (`.porno365_mirror_cache.json`)
- **Multi-Mirror Selector**:
  - Header quick-switcher popover (bottom sheet on mobile) automatically appears whenever any source has multiple selectable mirrors
  - Dedicated `/mirrors` console with latency telemetry, `Auto (Fastest)` reset, manual mirror pinning, and failover status banners
  - Manual pins persist across restarts and perform soft failover if a pinned mirror drops at runtime
- Category, tag, model, and multi-filter browsing (`/browse`) for both Sex-Studentki (`f=`) and Porno365 (`cc=`), plus live model search
- Hardened Range-capable HTML5 stream proxy (`/stream/{source}/{video_id}`) with per-hop SSRF redirect validation, `X-Content-Type-Options: nosniff`, quality switching, and clickable timecodes
- Server-rendered Jinja2 UI and JSON REST API (`/docs`)

## Installation

Install via `requirements.txt`:

```bash
git clone https://github.com/catochin/noodlescraper
cd noodlescraper
pip install -r requirements.txt
python run.py
```

Or install as an editable package (with optional dev tools `pytest`, `ruff`, `ty`):

```bash
pip install -e .
# With dev dependencies:
pip install -e ".[dev]"
python run.py
```

Open `http://127.0.0.1:6969`. Interactive API documentation is available at `http://127.0.0.1:6969/docs`.

## Configuration (`NOODLESCRAPER_*` Environment Variables)

All settings are optional and loaded via `noodlescraper.config.load_settings()`:

| Variable | Default | Description |
| --- | --- | --- |
| `NOODLESCRAPER_HOST` | `127.0.0.1` | Bind host for Uvicorn |
| `NOODLESCRAPER_PORT` | `6969` | Bind port for Uvicorn |
| `NOODLESCRAPER_RELOAD` | `false` | Enable Uvicorn hot reload (`1`/`true`/`yes`/`on`) |
| `NOODLESCRAPER_CACHE_DIR` | project root | Directory for mirror cache JSON files |
| `NOODLESCRAPER_MIRROR_CACHE_TTL` | `600` | Mirror cache TTL in seconds (min `10`) |
| `NOODLESCRAPER_HTTP_TIMEOUT` | `15` | Upstream scraper HTTP timeout in seconds |
| `NOODLESCRAPER_STREAM_TIMEOUT` | `30` | Upstream video stream proxy timeout in seconds |
| `NOODLESCRAPER_PORNO365_VERIFY_SSL` | `false` | Verify TLS certificates for Porno365 probes & streams |
| `NOODLESCRAPER_DISABLE_BG_REFRESH` | `false` | Skip startup background mirror refresh and warmup |

## Architecture

```text
noodlescraper/
├── __init__.py
├── app.py                   # FastAPI factory (create_app), lifespan, static mount, error handlers
├── config.py                # Frozen Settings dataclass & NOODLESCRAPER_* env loader
├── models.py                # Shared TypedDict schemas & MirrorProvider protocol
├── core/
│   ├── http_client.py       # ScraperHttpClient (failover + Cloudflare check) & versioned TTLCache
│   ├── mirrors.py           # MirrorManager (Bing discovery, probing, pinning, soft failover, atomic cache)
│   ├── parsing.py           # Pure stateless URL, duration, quality, and Lexbor HTML helpers
│   └── proxy.py             # Hardened Range-capable stream proxy with per-hop SSRF redirect validation
├── scrapers/
│   ├── noodle.py            # Async NoodleMagazine scraper
│   ├── studentki.py         # Async Sex-Studentki scraper & mirror validators
│   ├── porno365.py          # Async Porno365 scraper, walk-forward pagination & mirror validators
│   └── unified.py           # UnifiedScraper facade coordinating sources, mirrors, and streams
└── web/
    ├── api.py               # JSON REST API (/api/...), mirror controls, /stream/..., /health
    └── routes.py            # Server-rendered Jinja2 HTML routes (/, /search, /browse, /video, /mirrors)
run.py                       # Uvicorn entrypoint invoking noodlescraper.app:app
```

## API Endpoints

### Search
```text
GET /api/search?q={query}&page={page}&source={all|noodle|studentki|porno365}&with_sources={0|1}
```
Searches across one or all aggregators. Returns `videos`, `profiles` (matching models/authors), per-source `counts`, `max_page`, and pagination state.

### Browse
```text
GET /api/browse?source={studentki|porno365}&path={path}&f={filters}&cc={filters}&page={page}
```
Loads category, model, or feed listings along with sort links and multi-tag filter chips.

### Video Details
```text
GET /api/video/{source}/{video_id}
GET /api/video/{video_id}
```
Returns metadata, tags, actors, clickable timecodes, related items, and playable/downloadable stream sources.

### Stream Proxies
```text
GET /stream/{source}/{video_id}?q={quality_index}&download={0|1}
GET /stream/studentki/{video_id}?download={0|1}
GET /stream/porno365/{video_id}?q={quality_index}&download={0|1}
```
Proxies upstream MP4 streams with validated `Range` headers, per-hop SSRF redirect checks, and required `Referer` headers, automatically refreshing expired stream tokens on `403`/`404`/`410`.

### Mirrors & Health
```text
GET  /api/mirrors
POST /api/mirrors/refresh
POST /api/mirrors/select    # JSON body: {"source": "studentki"|"porno365", "url": "..."}
POST /api/mirrors/auto      # JSON body: {"source": "studentki"|"porno365"}
GET  /health
```
Inspects NoodleMagazine reachability plus all probed Sex-Studentki and Porno365 mirrors, triggers an immediate re-scan, pins a specific alive mirror, or resets a source back to automatic fastest-mirror selection.

## Requirements

- Python 3.11+
- `fastapi>=0.115,<1.0`, `uvicorn[standard]>=0.30,<1.0`, `jinja2>=3.1,<4.0`
- `curl-cffi>=0.7,<1.0`
- `selectolax>=0.3,<1.0` (Lexbor backend)

## License

MIT — see [LICENSE](LICENSE).
