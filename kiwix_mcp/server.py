from __future__ import annotations

import inspect
import json
import math
import os
import sqlite3
import re
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer

from .client import KiwixClient

_ZIM_DATE_RE = re.compile(r"_(20\d{2}-\d{2}(?:-\d{2})?)$")


def _infer_zim_date(library: str) -> str:
    m = _ZIM_DATE_RE.search((library or "").strip())
    return m.group(1) if m else ""


def _resolve_delta_db_path() -> Path | None:
    env_val = os.environ.get("KIWIX_DELTA_DB")
    if env_val is not None:
        raw = env_val.strip()
        if not raw or raw.lower() in {"0", "false", "none", "off"}:
            return None
        candidate = Path(raw).expanduser()
        return candidate if candidate.is_file() else None
    return None


def _build_overlay_client(base_client: KiwixClient) -> Any:
    try:
        delta_db = _resolve_delta_db_path()
        if delta_db is None:
            return base_client
        from kiwix_delta import DeltaStore, OverlayClient

        try:
            timeout = float(os.environ.get("KIWIX_DELTA_BACKFILL_TIMEOUT", "2"))
            if not math.isfinite(timeout) or timeout <= 0:
                timeout = 2.0
        except ValueError:
            timeout = 2.0
        store = DeltaStore(delta_db, read_only=True)
        return OverlayClient(store, base_client, backfill_timeout=timeout,
                             backfill_context=base_client.backfill_budget)
    except Exception:
        return base_client


mcp = MCPServer("kiwix-wikipedia")
_base_client = KiwixClient(
    archive_url=os.environ.get("KIWIX_ARCHIVE_URL"),
    book_override=os.environ.get("KIWIX_BOOK"),
)
_client = _build_overlay_client(_base_client)


def _format_article(article: dict[str, object]) -> str:
    library = str(article.get("library", ""))
    origin = str(article.get("origin") or "zim")
    fetched_at = str(article.get("fetched_at") or _infer_zim_date(library))
    header = [
        f"Title: {article['title']}",
        f"Library: {library}",
        f"Origin: {origin}",
    ]
    if fetched_at:
        header.append(f"Fetched: {fetched_at}")
    if article.get("revid"):
        header.append(f"Revision: {article['revid']}")
    header.extend(
        [
            f"Path: {article['path']}",
            f"URL: {article['url']}",
        ]
    )
    if article.get("section"):
        header.append(f"Filtered section: {article['section']}")
    if article.get("available_sections"):
        sections = article["available_sections"]
        preview = ", ".join(str(name)[:512] for name in sections[:25])
        if len(sections) > 25 or len(preview) > 500:
            preview = preview[:499] + "…"
        header.append("Available sections: " + preview)
    if article.get("truncated"):
        header.append("Truncated: true")
    return "\n".join(header) + "\n\n" + str(article["content"])


@mcp.tool()
async def list_libraries() -> str:
    """List primary ZIMs, reachable archive books and local delta libraries.

    Returns:
        JSON list of libraries with book_id, title, content_prefix, and summary/tags.
    """
    books = await _base_client.list_libraries()
    rows = [
        {
            "book_id": b.book_id,
            "title": b.title,
            "content_prefix": b.content_prefix,
            "summary": b.summary,
            "tags": b.tags,
        }
        for b in books
    ]
    list_delta = getattr(_client, "list_delta_libraries", None)
    if callable(list_delta):
        try:
            libraries = list_delta()
            if inspect.isawaitable(libraries):
                libraries = await libraries
        except sqlite3.Error:
            libraries = []
        seen = {b.book_id for b in books}
        for item in libraries:
            record = item if isinstance(item, dict) else {"id": item}
            name = record.get("id") or record.get("book_id")
            if name and name not in seen:
                seen.add(name)
                rows.append({
                    **record, "book_id": name, "title": record.get("name") or name,
                    "content_prefix": f"/delta/{name}",
                    "summary": "Local delta overlay", "tags": "delta", "origin": "delta",
                })
    return json.dumps(rows, ensure_ascii=False, indent=2)


@mcp.tool()
async def list_delta_libraries() -> str:
    """List local Delta libraries and active document counts without contacting Kiwix."""
    store = getattr(_client, "store", None)
    if store is None:
        return "[]"
    try:
        counts = store.list_libraries()
    except sqlite3.Error:
        return "[]"
    return json.dumps([{"library": name, "documents": n} for name, n in counts.items()],
                      ensure_ascii=False, indent=2)


@mcp.tool()
async def search_kiwix(query: str, library: str = "all", limit: int = 8) -> str:
    """Search Kiwix by domain, alias, or exact book ID.

    Groups: medical, repair, survival, coding, science, general. Groups interleave
    matching primary and archive books. "all" searches the primary and excludes
    Stack Overflow, Gutenberg, Survivor Library and Khan Academy. Request these
    by alias or ID, or use "coding" to include Stack Overflow.

    If enabled, local overlay results (origin="delta") rank ahead of ZIM results (origin="zim").

    Args:
        query: Search query string.
        library: Domain group, book_id, unambiguous substring/alias, or "all" (default).
        limit: Maximum number of results to return (1-25, default 8).

    Returns:
        JSON list of matching entries with library, title, path, snippet, origin, and fetched_at.
    """
    limit = max(1, min(int(limit), 25))
    results = await _client.search_kiwix(query=query, library=library, limit=limit)
    return json.dumps(
        [
            {
                "library": r.library,
                "title": r.title,
                "path": r.path,
                "snippet": r.snippet,
                "origin": getattr(r, "origin", "zim"),
                "fetched_at": getattr(r, "fetched_at", "") or _infer_zim_date(r.library),
            }
            for r in results
        ],
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def get_kiwix_article(
    title_or_path: str,
    library: str | None = None,
    section: str | None = None,
    max_chars: int = 12000,
) -> str:
    """Fetch and extract clean text from an article in any Kiwix library or fresh delta overlay.

    Args:
        title_or_path: Article title or full /delta/... or /content/<book_id>/... path returned by search_kiwix.
        library: Optional library book_id/alias when passing a plain title (auto-inferred from /delta/... and /content/... paths).
        section: Optional substring to filter to a specific section heading.
        max_chars: Maximum character length of extracted text (0-50000, default 12000).

    Returns:
        Article metadata (including Origin and Fetched provenance) and clean markdown-formatted text.
    """
    article = await _client.get_kiwix_article(
        title_or_path=title_or_path,
        library=library,
        section=section,
        max_chars=max_chars,
    )
    return _format_article(article)


@mcp.tool()
async def search_wikipedia(query: str, limit: int = 8) -> str:
    """Search the local Kiwix Wikipedia instance (with fresh delta overlay prioritized) for articles matching a query.

    Args:
        query: Search query string (keywords, exact title, name, place, or topic).
        limit: Maximum number of results to return (1-25, default 8).

    Returns:
        JSON list of matching articles with title, path, snippet, library, origin, and fetched_at.
    """
    limit = max(1, min(int(limit), 25))
    results = await _client.search_wikipedia(query=query, limit=limit)
    return json.dumps(
        [
            {
                "title": r.title,
                "path": r.path,
                "snippet": r.snippet,
                "library": r.library,
                "origin": getattr(r, "origin", "zim"),
                "fetched_at": getattr(r, "fetched_at", "") or _infer_zim_date(r.library),
            }
            for r in results
        ],
        ensure_ascii=False,
        indent=2,
    )


@mcp.tool()
async def get_wikipedia_article(
    title_or_path: str,
    section: str | None = None,
    max_chars: int = 12000,
    library: str | None = None,
) -> str:
    """Fetch and extract clean text (including infoboxes, headings, lists, and compact tables) from a Wikipedia article on Kiwix or fresh delta overlay.

    Args:
        title_or_path: Article title (e.g. "Mount Kilimanjaro") or path returned by search_wikipedia or search_kiwix.
        section: Optional substring to filter to a specific section heading (e.g. "History").
        max_chars: Maximum character length of extracted article text (0-50000, default 12000).
        library: Optional library override when passing a plain title (defaults to Wikipedia).

    Returns:
        Article metadata (including Origin and Fetched provenance) and clean markdown-formatted text.
    """
    article = await _client.get_wikipedia_article(
        title_or_path=title_or_path,
        section=section,
        max_chars=max_chars,
        library=library,
    )
    return _format_article(article)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
