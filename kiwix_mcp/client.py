from __future__ import annotations

import asyncio
import os
import re
import time
import xml.etree.ElementTree as ET
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from itertools import zip_longest
from urllib.parse import quote, unquote, urlparse, urlsplit

import httpx

DEFAULT_BASE_URL = "http://127.0.0.1:8080"
DEFAULT_TIMEOUT = 30.0
CATALOG_TTL = 600
CATALOG_RETRY = 30
CATALOG_MAX_AGE = 3600
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}


@dataclass(frozen=True)
class KiwixBook:
    book_id: str
    content_prefix: str  # e.g. "/content/wikipedia_en_all_maxi_2026-08"
    title: str
    summary: str = ""
    tags: str = ""


@dataclass(frozen=True)
class _Snapshot:
    books: tuple[KiwixBook, ...] = ()
    retry_at: float = 0
    expires_at: float = 0


class MissingBook(LookupError):
    """An unavailable book, distinct from an ambiguous selection."""


class CatalogUnavailable(RuntimeError):
    """No usable catalogue on any configured origin."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    path: str
    snippet: str
    library: str = ""


_LIBRARY_GROUPS = {
    "medical": [
        "mdwiki", "medlineplus", "nhs.uk_en_medicines", "libretexts.org_en_med",
        "wwwnc.cdc.gov", "medicalsciences.stackexchange", "irp.fas.org_en_military-medicine",
    ],
    "repair": [
        "mechanics.stackexchange", "ifixit", "diy.stackexchange", "electronics.stackexchange",
        "engineering.stackexchange",
    ],
    "survival": [
        "ready.gov", "cd3wdproject", "energypedia", "appropedia",
        "outdoors.stackexchange", "ham.stackexchange", "gardening.stackexchange",
        "cooking.stackexchange", "based.cooking", "foss.cooking", "armypubs",
    ],
    "coding": [
        "stackoverflow", "superuser", "askubuntu", "serverfault", "unix.stackexchange",
        "archlinux", "mankier", "openwrt", "developer.mozilla", "devdocs_",
        "security.stackexchange", "networkengineering.stackexchange", "dba.stackexchange",
        "raspberrypi.stackexchange", "arduino.stackexchange", "robotics.stackexchange",
        "devhints", "cheatography",
    ],
    "science": [
        "libretexts.org_en_", "physics.stackexchange", "chemistry.stackexchange",
        "biology.stackexchange", "math.stackexchange", "earthscience.stackexchange",
        "astronomy.stackexchange", "gis.stackexchange", "wikispecies", "wikibooks", "wikiversity",
    ],
    "general": [
        "wikipedia_en", "wikivoyage", "wikisource", "law.stackexchange",
        "history.stackexchange", "money.stackexchange",
    ],
}

_LARGE_ARCHIVES = ("stackoverflow", "gutenberg", "survivorlibrary", "khanacademy")
_LIBRARY_ALIASES: dict[str, str] = {
    **{prefix.split(".")[0]: prefix for group in _LIBRARY_GROUPS.values()
       for prefix in group if prefix.endswith(".stackexchange")},
    "bicycles": "bicycles.stackexchange",
    "woodworking": "woodworking.stackexchange",
    "3dprinting": "3dprinting.stackexchange",
    "pets": "pets.stackexchange",
    **{name: name for name in (
        *_LARGE_ARCHIVES, "ifixit", "mdwiki", "medlineplus", "energypedia", "appropedia",
        "mankier", "openwrt", "superuser", "askubuntu", "serverfault", "armypubs",
        "wikispecies", "wikiversity", "wikivoyage", "wikiquote", "wiktionary", "wikisource",
        "wikibooks", "cheatography", "devhints", "based.cooking", "foss.cooking",
    )},
    "nhs": "nhs.uk_en_medicines",
    "cdc": "wwwnc.cdc.gov",
    "ready": "ready.gov",
    "cd3wd": "cd3wdproject",
    "lowtech": "solar.lowtechmagazine",
    "usda": "usda-2015",
    "food": "zimgit-food-preparation",
    "python": "devdocs_en_python",
    "rust": "devdocs_en_rust",
    "wiki": "wikipedia_en",
    "wikipedia": "wikipedia_en",
    "archwiki": "archlinux",
    "arch": "archlinux",
    "mdn": "developer.mozilla.org",
    "osm": "openstreetmap",
    "openstreetmap": "openstreetmap",
    "disaster": "zimgit-post-disaster",
    "survival": "zimgit-post-disaster",
    "post-disaster": "zimgit-post-disaster",
    "medical": "libretexts.org_en_med",
    "medicine": "libretexts.org_en_med",
    "borden": "medcoe.army.mil_en_borden",
    "military-med": "irp.fas.org_en_military-medicine",
    "3dprint": "3dprinting.stackexchange",
    "3d-printing": "3dprinting.stackexchange",
}


def _matches_family(book_id: str, family: str) -> bool:
    # Some website IDs include a subdomain (e.g. www.ready.gov).
    # Do not let networkengineering match engineering, or math match mathoverflow.
    name = book_id.lower()
    return name.startswith(family) or "." + family in name


def _book_id_from_path(path: str) -> str:
    """Extract <book_id> from a /content/<book_id>/... path."""
    if path.startswith("/content/"):
        rest = path[len("/content/"):]
        return rest.split("/", 1)[0]
    return ""


def _validate_path_text(value: str, *, allow_raw_delims: bool = False) -> None:
    # Check before URL parsers strip controls or collapse traversal segments.
    # Raw '?'/'#' are rejected on URL paths and redirect headers, while encoded
    # delimiters (%23, %3F) inside real article titles (e.g. C#, What?) are allowed.
    for depth in range(5):
        bad_pattern = r"[\\\x00-\x1f\x7f-\x9f]" if (depth > 0 or allow_raw_delims) else r"[?#\\\x00-\x1f\x7f-\x9f]"
        if re.search(bad_pattern, value) or any(
            part in (".", "..") for part in value.split("/")
        ):
            raise ValueError("Unsafe Kiwix path")
        decoded = unquote(value)
        if decoded == value:
            return
        value = decoded
    raise ValueError("Too many layers of URL encoding")


def _content_path(path: str) -> str:
    _validate_path_text(path)
    book = _book_id_from_path(path)
    if not re.fullmatch(r"[A-Za-z0-9._-]+", book) or ".." in book or not path.startswith(f"/content/{book}/"):
        raise ValueError("Expected /content/<book_id>/<article>")
    return path


def _clean_ws(text: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", text).strip()


def _plain_text(markup: str) -> str:
    from bs4 import BeautifulSoup
    return _clean_ws(BeautifulSoup(markup, "lxml").get_text(" "))


def _normalize_article_title(raw: str) -> str:
    return _clean_ws(raw).replace(" ", "_")


def _strip_kiwix_prefix(href: str, content_prefix: str) -> str:
    """Normalize a Kiwix link into a clean /content/<book>/... path."""
    if not href:
        return ""
    try:
        path = urlparse(href).path
    except ValueError:
        return ""
    if not path.startswith("/content/"):
        path = f"{content_prefix}/{path.lstrip('/')}"
    book = _book_id_from_path(path)
    if not book or not path[len(f"/content/{book}"):].strip("/"):
        return ""
    return path


class KiwixClient:
    def __init__(
        self,
        base_url: str | None = None,
        book_override: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        *,
        archive_url: str | None = None,
    ) -> None:
        configured = base_url or os.getenv("KIWIX_BASE_URLS", "")
        self.base_urls = [u.strip().rstrip("/") for u in configured.split(",") if u.strip()]
        if not self.base_urls:
            self.base_urls = [(os.environ.get("KIWIX_BASE_URL") or DEFAULT_BASE_URL).rstrip("/")]
        self.base_url = self.base_urls[0]
        self.archive_url = (archive_url if archive_url is not None else os.getenv("KIWIX_ARCHIVE_URL", "")).strip().rstrip("/")
        self._archive_books: set[str] = set()
        self._refresh_after = 0.0
        self._catalog_lock = asyncio.Lock()
        self._ssl_context = None
        self._deadline = ContextVar("kiwix_backfill_deadline", default=None)
        self._primary = _Snapshot()
        self._archive = _Snapshot()
        self.book_override = (book_override or os.environ.get("KIWIX_BOOK") or "").strip() or None
        self.timeout = timeout
        self._cached_book: KiwixBook | None = None
        self._cached_books: list[KiwixBook] | None = None

    def _http(self) -> httpx.AsyncClient:
        # Reuse the trust store, but leave cookies and connection lifetimes
        # scoped to each operation. Mock transports need no TLS setup.
        if self._ssl_context is None:
            self._ssl_context = httpx.create_ssl_context()
        return httpx.AsyncClient(
            verify=self._ssl_context,
            base_url=self.base_url,
            timeout=self.timeout,
            follow_redirects=False,
            headers={"User-Agent": "kiwix-mcp/0.1"},
        )

    @contextmanager
    def backfill_budget(self, seconds: float):
        """Scope a short deadline to this search and its child tasks only."""
        token = self._deadline.set(asyncio.get_running_loop().time() + seconds)
        try:
            yield
        finally:
            self._deadline.reset(token)

    async def _request(
        self, http: httpx.AsyncClient, base: str, path: str, params: dict[str, str] | None,
        *, last: bool, archive: bool,
    ) -> httpx.Response:
        timeout = self.timeout if last and not archive else min(3.0, self.timeout)
        deadline = self._deadline.get()
        if deadline is not None:
            # Leave a usable slice for primary searches after slow optional
            # catalogues and failed mirrors. Group siblings share wall time.
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise httpx.ReadTimeout("Backfill deadline reached")
            fraction = 0.4 if archive or not last or path.startswith("/catalog/") else 0.9
            timeout = min(timeout, remaining * fraction)
        try:
            # httpx timeouts are per I/O operation. Also bound a slow stream.
            async with asyncio.timeout(timeout):
                if path not in ("/catalog/v2/entries", "/search", "/suggest"):
                    _content_path(path)
                response = await http.get(base + path, params=params, timeout=timeout, follow_redirects=False)
                origin = httpx.URL(base)
                for hop in range(6):
                    request = response.next_request
                    if request is None:
                        break
                    if hop == 5:
                        raise httpx.TooManyRedirects("Too many Kiwix redirects", request=request)
                    target = request.url
                    if (target.scheme, target.netloc) != (origin.scheme, origin.netloc) or target.userinfo:
                        raise ValueError("Cross-origin Kiwix redirect")
                    # Check the original Location as well as HTTPX's resolved URL.
                    location = response.headers["location"]
                    if path.startswith("/content/"):
                        _validate_path_text(location)
                        prefix = origin.path.rstrip("/")
                        if not target.path.startswith(prefix + "/"):
                            raise ValueError("Redirect outside Kiwix base path")
                        _content_path(target.path[len(prefix):])
                    else:
                        _validate_path_text(location.split("?", 1)[0])
                        if target.path != response.request.url.path:
                            raise ValueError("Unexpected Kiwix endpoint redirect")
                    response = await http.send(request, follow_redirects=False)
                return response
        except TimeoutError as exc:
            raise httpx.ReadTimeout("Kiwix request exceeded its deadline") from exc

    async def _get(
        self, http: httpx.AsyncClient, path: str, *, params: dict[str, str] | None = None,
        archive: bool = False,
    ) -> httpx.Response:
        """Retry only transport failures and 5xx on equivalent primary mirrors."""
        urls = [self.archive_url] if archive else self.base_urls
        for index, base in enumerate(urls):
            last = index == len(urls) - 1
            try:
                response = await self._request(http, base, path, params, last=last, archive=archive)
            except httpx.TransportError:
                if last:
                    raise
                continue
            if last or not response.is_server_error:
                return response
        raise RuntimeError("No Kiwix URL configured")

    async def _refresh(self, http: httpx.AsyncClient, old: _Snapshot, *,
                       archive: bool, force: bool) -> _Snapshot:
        if not force and time.monotonic() < old.retry_at:
            return old
        urls = [self.archive_url] if archive else self.base_urls
        for index, base in enumerate(urls):
            try:
                response = await self._request(
                    http, base, "/catalog/v2/entries", {"count": "-1"},
                    last=index == len(urls) - 1, archive=archive,
                )
                if response.is_client_error:
                    break
                response.raise_for_status()
                books = self._parse_catalog_entries(response.text)
            except (httpx.HTTPError, httpx.InvalidURL, ET.ParseError, ValueError):
                continue
            if books:
                now = time.monotonic()
                return _Snapshot(tuple(books), now + CATALOG_TTL, now + CATALOG_MAX_AGE)
        now = time.monotonic()
        if now < old.expires_at:
            return _Snapshot(old.books, min(now + CATALOG_RETRY, old.expires_at), old.expires_at)
        return _Snapshot(retry_at=now + CATALOG_RETRY)

    def _catalog_copy(self) -> list[KiwixBook]:
        if not self._cached_books:
            raise CatalogUnavailable("No usable Kiwix catalogue. Check servers or retry shortly.")
        return self._cached_books.copy()

    async def list_libraries(
        self,
        client: httpx.AsyncClient | None = None,
        force_refresh: bool = False,
        *, direct_read: bool = False,
    ) -> list[KiwixBook]:
        if not force_refresh and time.monotonic() < self._refresh_after:
            return self._catalog_copy()
        async with self._catalog_lock:
            if not force_refresh and time.monotonic() < self._refresh_after:
                return self._catalog_copy()
            if client is None:
                async with self._http() as http:
                    await self._update_catalog(http, force_refresh, direct_read)
            else:
                await self._update_catalog(client, force_refresh, direct_read)
            return self._catalog_copy()

    async def _update_catalog(self, client: httpx.AsyncClient, force: bool, direct_read: bool) -> None:
        # Stage both snapshots. Cancellation must never publish half a refresh.
        primary = await self._refresh(client, self._primary, archive=False, force=force)
        if direct_read and not primary.books and not self._archive.books:
            # A cold direct path can still work on the primary. Leave discovery
            # for the next search, without caching an incomplete snapshot.
            raise CatalogUnavailable("Primary catalogue unavailable")
        archive = _Snapshot(retry_at=float("inf"))
        if self.archive_url and self.archive_url not in self.base_urls:
            archive = await self._refresh(client, self._archive, archive=True, force=force)

        by_id = {}
        for book in primary.books:
            by_id.setdefault(book.book_id, book)
        self._archive_books = {book.book_id for book in archive.books} - by_id.keys()
        for book in archive.books:
            by_id.setdefault(book.book_id, book)
        self._primary, self._archive = primary, archive
        self._cached_books = list(by_id.values())
        self._cached_book = None
        self._refresh_after = min(primary.retry_at, archive.retry_at)

    async def resolve_book(
        self,
        library: str,
        client: httpx.AsyncClient | None = None,
    ) -> KiwixBook:
        raw = library.strip().strip("/")
        if not raw:
            return await self.get_book(client)
        books = await self.list_libraries(client)
        needle = _LIBRARY_ALIASES.get(raw.lower(), raw.lower())

        for b in books:
            if b.book_id.lower() == raw.lower():
                return b
        # Prefer a family prefix over embedded names (engineering vs networkengineering).
        prefixes = [b for b in books if _matches_family(b.book_id, needle)]
        if len(prefixes) == 1:
            return prefixes[0]
        for b in books:
            if b.title.lower() == raw.lower() or b.title.lower() == needle:
                return b

        if needle.endswith(".stackexchange"):
            matches = prefixes
        else:
            matches = [b for b in books if needle in b.book_id.lower() or needle in b.title.lower()]
        if not matches and raw.lower() in ("python", "rust"):
            matches = [b for b in books if raw.lower() in b.book_id.lower()]
        if not matches and raw.lower() == "military-med":
            return await self.resolve_book("borden", client)
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            # Prefer prefix/token match on book_id (e.g. "python" -> devdocs_en_python_*)
            id_matches = [b for b in matches if needle in b.book_id.lower()]
            if len(id_matches) == 1:
                return id_matches[0]
            choices = ", ".join(b.book_id for b in matches[:10])
            raise LookupError(f"Ambiguous library {library!r}; matches: {choices}")

        available = ", ".join(b.book_id for b in books)
        raise MissingBook(f"Library {library!r} not found. Available libraries: {available}")

    async def get_book(self, client: httpx.AsyncClient | None = None) -> KiwixBook:
        if self._cached_book is not None and (self.book_override or time.monotonic() < self._refresh_after):
            return self._cached_book
        if self.book_override:
            book_name = self.book_override.strip("/")
            prefix = f"/content/{book_name}"
            self._cached_book = KiwixBook(book_id=book_name, content_prefix=prefix, title=book_name)
            return self._cached_book

        books = await self.list_libraries(client)
        chosen = self._pick_wikipedia_book(books)
        self._cached_book = chosen
        return chosen

    @staticmethod
    def _parse_catalog_entries(xml_text: str) -> list[KiwixBook]:
        root = ET.fromstring(xml_text)
        books: list[KiwixBook] = []
        for entry in root.findall("atom:entry", ATOM_NS):
            title = (entry.findtext("atom:title", default="", namespaces=ATOM_NS) or "").strip()
            summary = _clean_ws(entry.findtext("atom:summary", default="", namespaces=ATOM_NS) or "")
            tags = _clean_ws(entry.findtext("atom:category", default="", namespaces=ATOM_NS) or "")
            if not tags:
                cat_terms = [c.attrib.get("term", "") for c in entry.findall("atom:category", ATOM_NS) if c.attrib.get("term")]
                tags = "; ".join(cat_terms)
            for link in entry.findall("atom:link", ATOM_NS):
                if link.get("type", "").split(";")[0].strip().lower() != "text/html":
                    continue
                try:
                    path = urlparse(link.get("href", "").strip()).path.rstrip("/")
                except ValueError:
                    continue
                book_id = _book_id_from_path(path)
                if not book_id or path != f"/content/{book_id}" or book_id in (".", ".."):
                    continue
                books.append(KiwixBook(book_id, path, title or book_id, summary, tags))
                break
        return books

    @staticmethod
    def _pick_wikipedia_book(books: list[KiwixBook]) -> KiwixBook:
        for family in ("wikipedia_en", "wikipedia"):
            for book in books:
                name = book.book_id.lower()
                if name == family or name.startswith(family + "_"):
                    return book
        raise MissingBook("No Wikipedia book found in the Kiwix catalog. Specify a library or KIWIX_BOOK.")

    async def search_kiwix(self, query: str, library: str = "all", limit: int = 8) -> list[SearchResult]:
        query = query.strip()
        if not query:
            return []
        limit = max(1, min(int(limit), 25))
        key = (library or "all").strip().lower()
        async with self._http() as http:
            if key in ("all", "*", ""):
                return await self._search_book(http, query, None, limit)
            if key not in _LIBRARY_GROUPS:
                try:
                    book = await self.resolve_book(library, http)
                except (CatalogUnavailable, MissingBook):
                    return []
                return await self._search_book(http, query, book, limit)

            try:
                books = await self.list_libraries(http)
            except (CatalogUnavailable, MissingBook):
                return []
            prefixes = _LIBRARY_GROUPS[key]
            slots = asyncio.Semaphore(8)

            async def search(book: KiwixBook) -> list[SearchResult]:
                async with slots:
                    return await self._search_book(http, query, book, limit)

            batches = await asyncio.gather(*(
                search(book) for book in books if any(_matches_family(book.book_id, p) for p in prefixes)
            ))
            merged: dict[str, SearchResult] = {}
            for row in zip_longest(*batches):
                for hit in row:
                    if hit is not None:
                        merged.setdefault(hit.path, hit)
                        if len(merged) == limit:
                            return list(merged.values())
            return list(merged.values())

    async def _search_book(
        self, http: httpx.AsyncClient, query: str, book: KiwixBook | None, limit: int,
    ) -> list[SearchResult]:
        prefix = book.content_prefix if book else ""
        archive = bool(book and book.book_id in self._archive_books)
        count = limit + 12 if book else 50
        common = {"pattern": query, "pageLength": str(count)}
        xml = {**common, "format": "xml"}
        html = common.copy()
        if book:
            xml["books.name"] = html["content"] = book.book_id
        requests = [("/search", xml, self._parse_search_xml), ("/search", html, self._parse_search_html)]
        if book:
            suggest = {"content": book.book_id, "term": query, "count": str(count)}
            requests.append(("/suggest", suggest, self._parse_suggest_json))

        for path, params, parse in requests:
            try:
                response = await self._get(http, path, params=params, archive=archive)
            except (httpx.RequestError, httpx.InvalidURL):
                # Do not repeat a failed request (e.g. timeout or redirect loop) for other formats.
                return []
            if response.status_code in (401, 403, 429):
                return []
            if response.status_code != 200:
                continue
            try:
                data = response.json() if path == "/suggest" else response.text
            except ValueError:
                continue
            hits: dict[str, SearchResult] = {}
            for hit in parse(data, prefix, count, query):
                if not hit.library or not hit.title:
                    continue
                if book and hit.library != book.book_id:
                    continue
                if not book and any(name in hit.library.lower() for name in _LARGE_ARCHIVES):
                    continue
                hits.setdefault(hit.path, hit)
                if len(hits) == limit:
                    break
            if hits:
                return list(hits.values())
        return []

    async def search_wikipedia(self, query: str, limit: int = 8) -> list[SearchResult]:
        query = query.strip()
        if not query:
            return []
        async with self._http() as http:
            try:
                book = await self.get_book(http)
            except CatalogUnavailable:
                return []
            except MissingBook:
                # An archive-only snapshot cannot establish absence on the primary.
                if self._primary.books:
                    raise
                return []
            if self.book_override and self.archive_url:
                try:
                    await self.list_libraries(http)
                except CatalogUnavailable:
                    pass
            return await self._search_book(http, query, book, max(1, min(int(limit), 25)))

    @staticmethod
    def _is_internal_path(title: str, path: str, query: str = "") -> bool:
        t = title.lower()
        p = unquote(path).lower()
        q = query.lower()
        if (
            "/questions/tagged/" in p
            or "/users/" in p
            or ("ifixit" in p and "/item/" in p)
            or ("_page=" in p and any(site in p for site in (
                "stackexchange", "stackoverflow", "superuser", "askubuntu", "serverfault", "/questions/",
            )))
            or t.startswith("_categories_partials_")
            or "/_categories_partials_" in p
            or "/_assets_/" in p
            or "/_exceptions/" in p
        ):
            return True
        if "category:" not in q and (t.startswith("category:") or "/category:" in p or "/category%3a" in p):
            return True
        return False

    @classmethod
    def _parse_search_xml(cls, xml_text: str, content_prefix: str, limit: int, query: str = "") -> list[SearchResult]:
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return []

        results: list[SearchResult] = []
        # kiwix-serve 3.x/4.x OpenSearch RSS XML (<channel><item>) or Atom (<entry>)
        items = root.findall(".//item")
        if items:
            for item in items:
                title_el = item.find("title")
                title = _clean_ws("".join(title_el.itertext())) if title_el is not None else ""
                link = (item.findtext("link") or "").strip()
                desc_el = item.find("description")
                raw_desc = "".join(desc_el.itertext()) if desc_el is not None else ""
                desc = _plain_text(raw_desc) if "<" in raw_desc else _clean_ws(raw_desc)
                path = _strip_kiwix_prefix(link, content_prefix)
                if title and path and not cls._is_internal_path(title, path, query):
                    results.append(SearchResult(title=title, path=path, snippet=desc, library=_book_id_from_path(path)))
                if len(results) >= limit:
                    break
            return results

        # Fallback: Atom entries
        for entry in root.findall(".//{http://www.w3.org/2005/Atom}entry"):
            title = _clean_ws(entry.findtext("{http://www.w3.org/2005/Atom}title") or "")
            link_el = entry.find("{http://www.w3.org/2005/Atom}link")
            href = link_el.attrib.get("href", "") if link_el is not None else ""
            sum_el = entry.find("{http://www.w3.org/2005/Atom}summary")
            summary = _clean_ws("".join(sum_el.itertext())) if sum_el is not None else ""
            path = _strip_kiwix_prefix(href, content_prefix)
            if title and path and not cls._is_internal_path(title, path, query):
                results.append(SearchResult(title=title, path=path, snippet=summary, library=_book_id_from_path(path)))
            if len(results) >= limit:
                break
        return results

    @classmethod
    def _parse_search_html(cls, html_text: str, content_prefix: str, limit: int, query: str = "") -> list[SearchResult]:
        from bs4 import BeautifulSoup
        soup = BeautifulSoup(html_text, "lxml")
        results: list[SearchResult] = []
        seen: set[str] = set()

        # kiwix-serve HTML search results typically sit in div.results > ul > li
        containers = soup.select("div.results li, ul.results li, #results li, .results-list li")
        if not containers:
            containers = soup.select("li")

        for li in containers:
            a = li.find("a", href=True)
            if not a:
                continue
            href = a["href"]
            if "/content/" not in href:
                continue
            path = _strip_kiwix_prefix(href, content_prefix)
            if not path or path in seen:
                continue
            title = _clean_ws(a.get_text(" "))
            if not title or not path or cls._is_internal_path(title, path, query):
                continue
            seen.add(path)
            cite = li.find("cite") or li.find(class_=re.compile("snippet|excerpt|desc", re.I))
            if cite is not None:
                snippet = _clean_ws(cite.get_text(" "))
            else:
                snippet_text = _clean_ws(li.get_text(" "))
                snippet = snippet_text[len(title):].strip(" -–—") if snippet_text.startswith(title) else snippet_text
            if len(snippet) > 400:
                snippet = snippet[:397] + "..."
            results.append(SearchResult(title=title, path=path, snippet=snippet, library=_book_id_from_path(path)))
            if len(results) >= limit:
                break
        return results

    @classmethod
    def _parse_suggest_json(cls, data: object, content_prefix: str, limit: int, query: str = "") -> list[SearchResult]:
        if not isinstance(data, list):
            return []
        results: list[SearchResult] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            # kiwix-serve /suggest returns entries with label/value/path/kind
            if item.get("kind") == "search":
                continue
            raw_title = item.get("value") or item.get("label")
            if not isinstance(raw_title, str) or not isinstance(item.get("path"), str):
                continue
            title = _plain_text(raw_title) if ("<" in raw_title or "&" in raw_title) else _clean_ws(raw_title)
            raw_path = str(item.get("path") or "")
            if not title or not raw_path:
                continue
            path = _strip_kiwix_prefix(raw_path, content_prefix)
            if not title or not path or cls._is_internal_path(title, path, query):
                continue
            results.append(SearchResult(title=title, path=path, snippet="(title suggestion)", library=_book_id_from_path(path)))
            if len(results) >= limit:
                break
        return results

    async def get_kiwix_article(
        self,
        title_or_path: str,
        library: str | None = None,
        section: str | None = None,
        max_chars: int = 12000,
    ) -> dict[str, object]:
        raw = title_or_path.strip()
        if raw.startswith("/delta/") or (raw.lower().startswith(("http://", "https://"))
                                        and urlparse(raw).path.startswith("/delta/")):
            raise LookupError("Local delta document missing or unavailable")
        is_url_or_path = raw.lower().startswith(("http://", "https://")) or raw.startswith("/")
        _validate_path_text(title_or_path, allow_raw_delims=not is_url_or_path)
        if raw.lower().startswith(("http://", "https://")):
            raw = _content_path(urlsplit(raw).path)
        elif raw.startswith("/") and not raw.startswith("/A/"):
            raw = _content_path(raw)
        if not raw:
            raise ValueError("title_or_path must not be empty")
        max_chars = max(0, min(int(max_chars), 50000))

        async with self._http() as http:
            path_book_id = _book_id_from_path(raw)
            if path_book_id:
                book = KiwixBook(book_id=path_book_id, content_prefix=f"/content/{path_book_id}", title=path_book_id)
            elif library and library.strip():
                book = await self.resolve_book(library, http)
            else:
                book = await self.get_book(http)

            # A pasted path or KIWIX_BOOK override may bypass resolve_book.
            deferred_archive = False
            if self.archive_url and (path_book_id or self.book_override):
                try:
                    await self.list_libraries(http, direct_read=True)
                except CatalogUnavailable:
                    deferred_archive = True
            archive = book.book_id in self._archive_books
            candidates = self._candidate_paths(raw, book.content_prefix)
            resp: httpx.Response | None = None
            resolved_url = ""

            for path in candidates:
                try:
                    r = await self._get(http, path, archive=archive)
                except httpx.TransportError:
                    if not deferred_archive:
                        raise
                    r = None
                if deferred_archive and (r is None or r.status_code == 404 or r.is_server_error):
                    # Primary content failed too. Only retry on an archive
                    # that advertises this specific book.
                    deferred_archive = False
                    try:
                        await self.list_libraries(http)
                    except CatalogUnavailable:
                        pass
                    if book.book_id in self._archive_books:
                        archive = True
                        r = await self._get(http, path, archive=True)
                    elif r is None:
                        raise CatalogUnavailable("No reachable source for this article")
                if r.status_code == 200 and "text/html" in r.headers.get("content-type", "").lower():
                    resp = r
                    resolved_url = str(r.url)
                    break

            # Keep fallback search on the same book and server.
            if resp is None:
                fallback_hits = await self._search_book(http, raw.replace("_", " "), book, 3)
                for hit in fallback_hits:
                    r = await self._get(http, hit.path, archive=archive)
                    if r.status_code == 200 and "text/html" in r.headers.get("content-type", "").lower():
                        resp = r
                        resolved_url = str(r.url)
                        break

            if resp is None:
                origin = self.archive_url if archive else self.base_url
                raise LookupError(f"Could not find article for {title_or_path!r} in library {book.book_id!r} on {origin}")

            parsed = self._extract_article(resp.text, section=section, max_chars=max_chars)
            resolved_path = urlparse(resolved_url).path
            return {
                "title": parsed["title"] or unquote(resolved_path.rsplit("/", 1)[-1]).replace("_", " "),
                "library": _book_id_from_path(resolved_path) or book.book_id,
                "path": resolved_path,
                "url": resolved_url,
                "section": section,
                "truncated": parsed["truncated"],
                "available_sections": parsed["sections"],
                "content": parsed["content"],
            }

    async def get_wikipedia_article(
        self,
        title_or_path: str,
        section: str | None = None,
        max_chars: int = 12000,
        library: str | None = None,
    ) -> dict[str, object]:
        return await self.get_kiwix_article(
            title_or_path=title_or_path,
            library=library,
            section=section,
            max_chars=max_chars,
        )

    @staticmethod
    def _candidate_paths(raw: str, content_prefix: str) -> list[str]:
        is_url_or_path = raw.lower().startswith(("http://", "https://")) or raw.startswith("/") or raw.startswith("A/")
        _validate_path_text(raw, allow_raw_delims=not is_url_or_path)
        if raw.lower().startswith(("http://", "https://")):
            return [_content_path(urlsplit(raw).path)]
        if raw.startswith("/") and not raw.startswith("/A/"):
            return [_content_path(raw)]
        _content_path(content_prefix + "/")
        stripped = raw.lstrip("/")
        if stripped.startswith("A/"):
            return [f"{content_prefix}/{stripped}", f"{content_prefix}/{stripped[2:]}"]
        norm = quote(_normalize_article_title(stripped), safe="/():,-'._~!")
        # Modern Wikipedia ZIMs omit the A/ namespace prefix, while older ZIMs include A/
        return [f"{content_prefix}/{norm}", f"{content_prefix}/A/{norm}"]

    @staticmethod
    def _extract_article(html_text: str, section: str | None = None, max_chars: int = 12000) -> dict[str, object]:
        from bs4 import BeautifulSoup, Comment, NavigableString, Tag
        soup = BeautifulSoup(html_text, "lxml")

        title = ""
        h1 = soup.find("h1")
        if h1:
            title = _clean_ws(h1.get_text(" "))
        elif soup.title:
            title = _clean_ws(soup.title.get_text(" ").replace(" - Wikipedia", ""))

        root = (
            soup.select_one("#mw-content-text .mw-parser-output")
            or soup.select_one("#mw-content-text")
            or soup.select_one("main")
            or soup.select_one("article")
            or soup.body
            or soup
        )

        # One traversal instead of a separate selector pass per exclusion.
        skip_tags = {"script", "style", "noscript", "iframe", "svg", "footer", "nav", "template"}
        skip_classes = {
            "navbox", "vertical-navbox", "sistersitebox", "mw-editsection", "reference",
            "reflist", "mw-references-wrap", "noprint", "metadata", "hatnote", "portal",
            "mw-empty-elt", "toc", "mw-jump-link", "shortdescription",
        }
        for node in root.find_all(True):
            if node.decomposed:  # Its parent was already removed.
                continue
            if (node.name in skip_tags or node.has_attr("hidden") or node.get("id") == "toc"
                    or not skip_classes.isdisjoint(node.get("class", ()))):
                node.decompose()

        sections_list: list[str] = []
        blocks: list[tuple[tuple[str, ...], str]] = []
        headings: dict[int, str] = {}
        current_section = ("Lead",)

        def format_infobox(tbl: Tag) -> str:
            rows_out: list[str] = []
            for tr in tbl.find_all("tr"):
                th = tr.find("th")
                td = tr.find("td")
                if th and td:
                    k = _clean_ws(th.get_text(" "))
                    v = _clean_ws(td.get_text(" "))
                    if k and v:
                        rows_out.append(f"- **{k}**: {v}")
                elif th and not td:
                    hdr = _clean_ws(th.get_text(" "))
                    if hdr and len(hdr) < 120:
                        rows_out.append(f"### {hdr}")
            if not rows_out:
                return ""
            return "### Infobox\n" + "\n".join(rows_out)

        def format_table(tbl: Tag) -> str:
            rows_out: list[str] = []
            for tr in tbl.find_all("tr")[:40]:
                cells = [_clean_ws(c.get_text(" ")).replace("|", "/") for c in tr.find_all(["th", "td"], recursive=False)]
                if any(cells):
                    rows_out.append("| " + " | ".join(cells) + " |")
            if not rows_out:
                return ""
            if len(rows_out) >= 2:
                col_count = rows_out[0].count("|") - 1
                sep = "| " + " | ".join(["---"] * max(1, col_count)) + " |"
                rows_out.insert(1, sep)
            return "\n".join(rows_out)

        def walk_container(container: Tag) -> None:
            nonlocal current_section
            for child in container.children:
                if isinstance(child, NavigableString):
                    if not isinstance(child, Comment) and (text := _clean_ws(str(child))):
                        blocks.append((current_section, text))
                    continue
                if not isinstance(child, Tag):
                    continue
                name = child.name.lower()
                classes = set(child.get("class") or [])

                if name in {"h1", "head"}:
                    continue

                if name in {"h2", "h3", "h4", "h5", "h6"}:
                    htxt = _clean_ws(child.get_text(" "))
                    if htxt:
                        level = int(name[1])
                        for previous in list(headings):
                            if previous >= level:
                                del headings[previous]
                        headings[level] = htxt
                        sections_list.append(htxt)
                        current_section = tuple(headings.values())
                        blocks.append((current_section, f"{'#' * level} {htxt}"))
                    continue

                if name == "table":
                    if any("infobox" in c for c in classes) or child.find_parent(class_="infobox"):
                        txt = format_infobox(child)
                    else:
                        txt = format_table(child)
                    if txt:
                        blocks.append((current_section, txt))
                    continue

                if name in {"p", "summary", "figcaption"}:
                    txt = _clean_ws(child.get_text(" "))
                    if txt:
                        blocks.append((current_section, txt))
                    continue

                if name in {"ul", "ol"}:
                    items = []
                    for li in child.find_all("li", recursive=False):
                        ltxt = _clean_ws(li.get_text(" "))
                        if ltxt:
                            items.append(f"- {ltxt}")
                    if items:
                        blocks.append((current_section, "\n".join(items[:80])))
                    continue

                if name == "dl":
                    items = []
                    for sub in child.find_all(["dt", "dd"], recursive=False):
                        stxt = _clean_ws(sub.get_text(" "))
                        if stxt:
                            prefix = "**" if sub.name == "dt" else "  "
                            suffix = "**" if sub.name == "dt" else ""
                            items.append(f"{prefix}{stxt}{suffix}")
                    if items:
                        blocks.append((current_section, "\n".join(items[:80])))
                    continue

                if name == "pre":
                    txt = child.get_text("\n").strip()
                    if txt:
                        blocks.append((current_section, f"```\n{txt}\n```"))
                    continue

                start = len(blocks)
                walk_container(child)
                if name == "blockquote":
                    for index in range(start, len(blocks)):
                        ancestors, text = blocks[index]
                        blocks[index] = (ancestors, "> " + text.replace("\n", "\n> "))

        walk_container(root)

        if section:
            needle = section.strip().lower()
            filtered = [txt for ancestors, txt in blocks if any(needle in h.lower() for h in ancestors)]
            if not filtered:
                available = ", ".join(sections_list[:25]) or "none"
                text_parts = [f"Section matching {section!r} not found. Available sections: {available}"]
            else:
                text_parts = [f"# {title}" if title else "", *filtered]
        else:
            text_parts = [f"# {title}" if title else "", *(txt for _, txt in blocks)]

        full_text = "\n\n".join(p for p in text_parts if p).strip()
        truncated = len(full_text) > max_chars
        if truncated:
            suffix = "\n\n...[truncated]"[:max_chars]
            budget = max_chars - len(suffix)
            cut = full_text[:budget].rsplit("\n", 1)[0]
            if len(cut) < budget * 0.7:
                cut = full_text[:budget]
            full_text = cut.rstrip() + suffix

        return {
            "title": title,
            "content": full_text,
            "sections": sections_list,
            "truncated": truncated,
        }
