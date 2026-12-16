"""Startup script for NoodleScraper FastAPI application."""

from __future__ import annotations

import uvicorn

from noodlescraper.config import load_settings


def main() -> None:
    settings = load_settings()
    uvicorn.run(
        "noodlescraper.app:app",
        host=settings.host,
        port=settings.port,
        reload=settings.reload,
        log_level="info",
    )


if __name__ == "__main__":
    main()
