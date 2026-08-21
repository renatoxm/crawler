#!/usr/bin/env python3
"""Sample deep crawl: save a site into ./sites/<hostname>/ without LLM extraction.

Usage:
  python sample_crawl.py https://example.com
  python sample_crawl.py https://docs.crawl4ai.com --max-pages 50 --max-depth 2
  python sample_crawl.py https://example.com --site my-archive
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, AsyncIterator, Iterable
from urllib.parse import unquote, urlparse, urlunparse

from crawl4ai import (
    AsyncWebCrawler,
    BrowserConfig,
    CacheMode,
    CrawlerRunConfig,
    DefaultMarkdownGenerator,
    LXMLWebScrapingStrategy,
)
from crawl4ai.deep_crawling import BFSDeepCrawlStrategy
from crawl4ai.deep_crawling.filters import (
    ContentTypeFilter,
    DomainFilter,
    FilterChain,
    URLPatternFilter,
)

ROOT = Path(__file__).resolve().parent
SITES_ROOT = ROOT / "sites"

SITE_DIR: Path = SITES_ROOT / "example.com"
PRIMARY_HOST = "example.com"
START_URL = "https://example.com/"

MAX_PAGES = 100
MAX_DEPTH = 3

# Optional extra paths to crawl if BFS misses them (relative to the site origin).
SEED_PATHS: list[str] = [
    "/",
]


def host_from_url(url: str) -> str:
    host = (urlparse(url).netloc or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def configure_site(start_url: str, site_name: str | None = None) -> Path:
    """Point SITE_DIR at sites/<hostname>/ for the crawl."""
    global SITE_DIR, PRIMARY_HOST, START_URL
    parsed = urlparse(start_url)
    if not parsed.scheme:
        start_url = "https://" + start_url
        parsed = urlparse(start_url)
    if not parsed.path:
        start_url = start_url.rstrip("/") + "/"
    START_URL = start_url
    PRIMARY_HOST = site_name or host_from_url(start_url)
    if not PRIMARY_HOST:
        raise ValueError(f"Could not determine site host from URL: {start_url}")
    SITE_DIR = SITES_ROOT / PRIMARY_HOST
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    return SITE_DIR


def seed_urls() -> list[str]:
    origin = f"https://{PRIMARY_HOST}"
    urls = [f"{origin}{path}" for path in SEED_PATHS]
    if START_URL not in urls and normalize_url(START_URL) not in {
        normalize_url(u) for u in urls
    }:
        urls.insert(0, START_URL)
    return urls


def normalize_url(url: str) -> str:
    parsed = urlparse(url)
    path = parsed.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/") + "/"
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return urlunparse(("https", host, path, "", "", ""))


def url_to_relpath(url: str) -> Path:
    parsed = urlparse(url)
    raw_path = unquote(parsed.path or "/")
    if not raw_path or raw_path == "/":
        rel = Path("index")
    else:
        rel = Path(*[part for part in raw_path.strip("/").split("/") if part])
    if rel.suffix.lower() in {".html", ".htm", ".md", ".json"}:
        rel = rel.with_suffix("")
    if not rel.parts:
        rel = Path("index")
    resolved = (SITE_DIR / rel).resolve()
    if SITE_DIR not in resolved.parents and resolved != SITE_DIR:
        safe = re.sub(r"[^a-zA-Z0-9._-]+", "_", raw_path.strip("/")) or "page"
        rel = Path(safe)
    return rel


def link_hrefs(links: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not isinstance(links, dict):
        return out
    for kind, items in links.items():
        hrefs: list[str] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("href"):
                    hrefs.append(item["href"])
                elif isinstance(item, str):
                    hrefs.append(item)
        out[kind] = hrefs
    return out


def media_urls(media: Any) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    if not isinstance(media, dict):
        return out
    for kind, items in media.items():
        urls: list[str] = []
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict):
                    src = item.get("src") or item.get("href") or item.get("url")
                    if src:
                        urls.append(src)
                elif isinstance(item, str):
                    urls.append(item)
        out[kind] = urls
    return out


def markdown_text(result: Any) -> str:
    md = getattr(result, "markdown", None)
    if md is None:
        return ""
    raw = getattr(md, "raw_markdown", None)
    if raw:
        return raw
    return str(md)


def save_result(result: Any) -> dict[str, Any]:
    url = result.url or ""
    rel = url_to_relpath(url)
    (SITE_DIR / rel.parent).mkdir(parents=True, exist_ok=True)
    stem = SITE_DIR / rel

    md_path = stem.with_suffix(".md")
    html_path = stem.with_suffix(".html")
    json_path = stem.with_suffix(".json")

    metadata = result.metadata or {}
    record = {
        "url": url,
        "redirected_url": getattr(result, "redirected_url", None),
        "success": bool(result.success),
        "status_code": result.status_code,
        "title": metadata.get("title") if isinstance(metadata, dict) else None,
        "error_message": result.error_message,
        "depth": metadata.get("depth") if isinstance(metadata, dict) else None,
        "links": link_hrefs(result.links),
        "media": media_urls(result.media),
        "files": {
            "markdown": str(md_path.relative_to(ROOT)),
            "html": str(html_path.relative_to(ROOT)),
            "json": str(json_path.relative_to(ROOT)),
        },
    }

    md_path.write_text(markdown_text(result), encoding="utf-8")
    html_path.write_text(result.html or "", encoding="utf-8")
    json_path.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    return record


async def iterate_results(stream: Any) -> AsyncIterator[Any]:
    if hasattr(stream, "__aiter__"):
        async for item in stream:
            yield item
        return
    if isinstance(stream, Iterable):
        for item in stream:
            yield item
        return
    yield stream


def make_deep_config() -> CrawlerRunConfig:
    filter_chain = FilterChain(
        [
            DomainFilter(allowed_domains=[PRIMARY_HOST, f"www.{PRIMARY_HOST}"]),
            ContentTypeFilter(allowed_types=["text/html"]),
            URLPatternFilter(
                patterns=[
                    "*login*",
                    "*signin*",
                    "*sign-in*",
                    "*signup*",
                    "*sign-up*",
                    "*checkout*",
                ],
                reverse=True,
            ),
        ]
    )
    return CrawlerRunConfig(
        deep_crawl_strategy=BFSDeepCrawlStrategy(
            max_depth=MAX_DEPTH,
            include_external=False,
            max_pages=MAX_PAGES,
            filter_chain=filter_chain,
        ),
        scraping_strategy=LXMLWebScrapingStrategy(),
        markdown_generator=DefaultMarkdownGenerator(),
        cache_mode=CacheMode.BYPASS,
        stream=True,
        verbose=True,
        word_count_threshold=1,
        exclude_external_links=True,
    )


def make_seed_config() -> CrawlerRunConfig:
    return CrawlerRunConfig(
        scraping_strategy=LXMLWebScrapingStrategy(),
        markdown_generator=DefaultMarkdownGenerator(),
        cache_mode=CacheMode.BYPASS,
        stream=True,
        verbose=True,
        word_count_threshold=1,
        exclude_external_links=True,
    )


def already_crawled(url: str, crawled: set[str]) -> bool:
    normalized = normalize_url(url)
    variants = {
        normalized,
        normalized.rstrip("/"),
        normalized if normalized.endswith("/") else normalized + "/",
    }
    return any(item in crawled for item in variants)


async def crawl() -> dict[str, Any]:
    SITE_DIR.mkdir(parents=True, exist_ok=True)
    crawled: set[str] = set()
    pages: list[dict[str, Any]] = []
    failures: list[dict[str, Any]] = []

    browser_config = BrowserConfig(headless=True, verbose=True)
    deep_config = make_deep_config()
    seed_config = make_seed_config()

    async with AsyncWebCrawler(config=browser_config) as crawler:
        stream = await crawler.arun(url=START_URL, config=deep_config)
        async for result in iterate_results(stream):
            record = save_result(result)
            crawled.add(normalize_url(result.url))
            if result.redirected_url:
                crawled.add(normalize_url(result.redirected_url))
            if result.success:
                pages.append(record)
                print(f"saved {result.url} -> {record['files']['markdown']}")
            else:
                failures.append(record)
                print(f"failed {result.url}: {result.error_message}")

        missing = [url for url in seed_urls() if not already_crawled(url, crawled)]
        if missing:
            print(f"crawling {len(missing)} seed URLs not reached by BFS")
            leftover = await crawler.arun_many(urls=missing, config=seed_config)
            async for result in iterate_results(leftover):
                record = save_result(result)
                crawled.add(normalize_url(result.url))
                if result.success:
                    pages.append(record)
                    print(f"saved seed {result.url} -> {record['files']['markdown']}")
                else:
                    failures.append(record)
                    print(f"failed seed {result.url}: {result.error_message}")

    manifest = {
        "started_from": START_URL,
        "site": PRIMARY_HOST,
        "output_dir": str(SITE_DIR.relative_to(ROOT)),
        "crawled_at": datetime.now(timezone.utc).isoformat(),
        "page_count": len(pages),
        "failure_count": len(failures),
        "pages": pages,
        "failures": failures,
    }
    (SITE_DIR / "_manifest.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return manifest


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Deep-crawl a site into sites/<hostname>/ (markdown + HTML + JSON)."
    )
    parser.add_argument(
        "url",
        nargs="?",
        default="https://example.com/",
        help="Start URL (default: https://example.com/)",
    )
    parser.add_argument(
        "--site",
        dest="site_name",
        default=None,
        help="Output folder name under sites/ (default: hostname from URL)",
    )
    parser.add_argument("--max-pages", type=int, default=MAX_PAGES)
    parser.add_argument("--max-depth", type=int, default=MAX_DEPTH)
    return parser.parse_args()


def main() -> None:
    global MAX_PAGES, MAX_DEPTH
    args = parse_args()
    MAX_PAGES = args.max_pages
    MAX_DEPTH = args.max_depth
    out = configure_site(args.url, site_name=args.site_name)
    print(f"crawling {START_URL} -> {out.relative_to(ROOT)}/")
    manifest = asyncio.run(crawl())
    print(
        f"done: {manifest['page_count']} pages, "
        f"{manifest['failure_count']} failures, "
        f"manifest at {SITE_DIR / '_manifest.json'}"
    )


if __name__ == "__main__":
    main()
