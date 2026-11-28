"""
Zero-dependency free web search helper for zero-copy-agent.
Queries DuckDuckGo HTML without API keys to fetch up-to-date troubleshooting snippets.
"""
from __future__ import annotations

import html
import logging
import re
from typing import List, Tuple
from urllib.parse import parse_qs, unquote, urlparse

import httpx

logger = logging.getLogger("zcao.web_search")

_DDG_HTML_URL = "https://html.duckduckgo.com/html/"
_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_TECH_HINT_RE = re.compile(
    r"\b(error|exception|api|sdk|library|traceback|syntax|timeout|failed|undefined|null|"
    r"module|package|import|js|py|python|javascript|typescript|three|webgl|shader|"
    r"fastapi|ollama|playwright|cdp|react|vite|css|html)\b",
    re.IGNORECASE,
)


def _enrich_query_year(query: str) -> str:
    clean = " ".join((query or "").split())
    if not clean:
        return ""
    if not re.search(r"\b20\d{2}\b", clean) and _TECH_HINT_RE.search(clean):
        return f"{clean} 2026"
    return clean


def _strip_tags(raw: str) -> str:
    no_tags = re.sub(r"<[^>]+>", " ", raw or "")
    return " ".join(html.unescape(no_tags).split())


def _decode_ddg_url(href: str) -> str:
    if "uddg=" in href:
        parsed = urlparse(href)
        uddg = parse_qs(parsed.query).get("uddg")
        if uddg:
            return unquote(uddg[0])
    if href.startswith("//"):
        return f"https:{href}"
    return href


def _parse_ddg_html(body: str, max_results: int) -> List[Tuple[str, str, str]]:
    results: List[Tuple[str, str, str]] = []
    title_pattern = re.compile(
        r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]+)"[^>]*>(.*?)</a>',
        re.DOTALL | re.IGNORECASE,
    )
    snippet_pattern = re.compile(
        r'<a[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>|'
        r'<div[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</div>',
        re.DOTALL | re.IGNORECASE,
    )

    titles = list(title_pattern.finditer(body))
    snippets = list(snippet_pattern.finditer(body))

    for idx, m in enumerate(titles[:max_results]):
        href = _decode_ddg_url(html.unescape(m.group(1)))
        title = _strip_tags(m.group(2))
        snip = ""
        if idx < len(snippets):
            snip_raw = snippets[idx].group(1) or snippets[idx].group(2) or ""
            snip = _strip_tags(snip_raw)
        if title and href:
            results.append((title, href, snip))
    return results


async def search_solution(query: str, max_results: int = 5) -> str:
    """
    Searches DuckDuckGo HTML without API keys and returns a compact text digest.
    Never raises on network/parse failures (returns empty string).
    """
    enriched = _enrich_query_year(query)
    if not enriched:
        return ""

    limit = max(1, min(10, int(max_results or 5)))
    try:
        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": _DEFAULT_UA},
        ) as client:
            resp = await client.post(_DDG_HTML_URL, data={"q": enriched})
            resp.raise_for_status()
            parsed = _parse_ddg_html(resp.text, limit)
    except Exception as exc:
        logger.warning(f'[WebSearch] query="{enriched}" failed: {exc}')
        return ""

    logger.info(f'[WebSearch] query="{enriched}" results={len(parsed)}')
    if not parsed:
        return ""

    lines = [f"Результаты веб-поиска по '{enriched}':"]
    for i, (title, url, snip) in enumerate(parsed, 1):
        lines.append(f"{i}. {title} ({url})")
        if snip:
            lines.append(f"   {snip[:260]}")
    return "\n".join(lines)
