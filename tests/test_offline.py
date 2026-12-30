import asyncio
import os
import unittest
from unittest.mock import patch

import httpx

from kiwix_mcp.client import CatalogUnavailable, KiwixClient
from test_client import catalog, rss


class Offline(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.requests = []

    def client(self, handler, base="http://primary", **kwargs):
        async def transport(request):
            self.requests.append((request.url.host, request.url.path))
            return await handler(request)
        client = KiwixClient(base_url=base, **kwargs)
        client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(transport))
        return client

    async def test_concurrent_refresh_and_copy(self):
        async def handler(request):
            await asyncio.sleep(0)
            return catalog("wikipedia_en", "mdwiki", "mdwiki")
        client = self.client(handler)
        results = await asyncio.gather(*(client.list_libraries() for _ in range(16)))
        results[0].clear()
        self.assertEqual(len(results[1]), 2)
        self.assertEqual(len(await client.list_libraries()), 2)
        self.assertEqual(len(self.requests), 1)

    async def test_stale_expiry_and_recovery(self):
        async def handler(request):
            if down:
                raise httpx.ConnectError("offline")
            return catalog(book)
        now = 10
        book, down = "wikipedia_en_old", False
        client = self.client(handler)
        with patch("kiwix_mcp.client.time") as clock:
            clock.monotonic.side_effect = lambda: now
            self.assertEqual((await client.get_book()).book_id, book)
            now += 601
            down = True
            self.assertEqual((await client.get_book()).book_id, book)
            now += 29
            self.assertEqual((await client.get_book()).book_id, book)
            self.assertEqual(len(self.requests), 2)
            now += 3000
            with self.assertRaises(CatalogUnavailable):
                await client.get_book()
            for lib in ["general", "wiki"]:
                self.assertEqual(await client.search_kiwix("x", lib), [])
            self.assertEqual(len(self.requests), 3)
            down, book = False, "wikipedia_en_new"
            await client.list_libraries(force_refresh=True)
            self.assertEqual((await client.get_book()).book_id, book)

    async def test_archive_retries_independently(self):
        async def handler(request):
            if request.url.host == "primary":
                return catalog("wikipedia_en")
            if len(self.requests) == 2:
                return httpx.Response(200, text="<bad")
            return catalog("wikipedia_en", "mdwiki")
        client = self.client(handler, archive_url="http://archive")
        with patch("kiwix_mcp.client.time") as clock:
            clock.monotonic.return_value = 5
            self.assertEqual(len(await client.list_libraries()), 1)
            clock.monotonic.return_value = 36
            self.assertEqual(len(await client.list_libraries()), 2)
            self.assertEqual(client._archive_books, {"mdwiki"})
            self.assertEqual([h for h, _ in self.requests], ["primary", "archive", "archive"])

    async def test_primary_down_archive_available(self):
        async def handler(request):
            if request.url.host == "primary":
                raise httpx.ConnectTimeout("down")
            if request.url.path.startswith("/catalog"):
                return catalog("mdwiki")
            return rss("/content/mdwiki/result")
        client = self.client(handler, archive_url="http://archive")
        self.assertEqual((await client.search_kiwix("x", "medical"))[0].title, "result")
        self.assertEqual(self.requests[-1], ("archive", "/search"))

    async def test_cancelled_owner_releases_waiters_without_partial_state(self):
        started = asyncio.Event()

        async def handler(request):
            if len(self.requests) == 2:
                started.set()
                await asyncio.Event().wait()
            return catalog("partial" if len(self.requests) == 1 else request.url.host)
        client = self.client(handler, archive_url="http://archive")
        task = asyncio.create_task(client.list_libraries())
        await asyncio.wait_for(started.wait(), 1)
        waiter = asyncio.create_task(client.list_libraries())
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        books = await asyncio.wait_for(waiter, 1)
        self.assertEqual([b.book_id for b in books], ["primary", "archive"])

    async def test_timeout_mirror_and_cancel_transport(self):
        cancelled = []
        async def handler(request):
            if request.url.host == "slow":
                try:
                    await asyncio.Event().wait()
                finally:
                    cancelled.append(request.url.path)
            return catalog("wikipedia_en") if request.url.path.startswith("/catalog") else rss("/content/wikipedia_en/x")
        client = self.client(handler, "http://slow,http://fast", timeout=.02)
        hits = await asyncio.wait_for(client.search_wikipedia("x"), 1)
        self.assertEqual(hits[0].title, "x")
        self.assertEqual(cancelled, ["/catalog/v2/entries", "/search"])

    async def test_empty_and_broken_catalogues_try_equivalent_mirror(self):
        async def handler(request):
            if request.url.host == "bad":
                return httpx.Response(200, text="<feed")
            if request.url.host == "empty":
                return catalog()
            return catalog("mdwiki")
        client = self.client(handler, "http://bad,http://empty,http://good")
        self.assertEqual((await client.list_libraries())[0].book_id, "mdwiki")
        with self.assertRaises(LookupError):
            await client.get_book()

    async def test_corrupt_links_skip_only_bad_entries(self):
        async def handler(request):
            if request.url.path.startswith("/catalog"):
                return httpx.Response(200, text="""<feed xmlns="http://www.w3.org/2005/Atom">
                    <entry><link type="text/html" href="http://[bad"/></entry>
                    <entry><link type="text/html" href="/content/"/></entry>
                    <entry><link type="text/html" href="/wrong/path"/>
                    <link type="text/html; charset=UTF-8" href="/content/wikipedia_en/"/></entry></feed>""")
            return rss("http://[bad", "/content/wikipedia_en/valid")
        client = self.client(handler)
        books = await client.list_libraries()
        self.assertEqual([b.title for b in books], ["wikipedia_en"])
        self.assertEqual((await client.search_wikipedia("x"))[0].title, "valid")

    async def test_direct_path_and_override_without_catalog(self):
        async def handler(request):
            if request.url.path.startswith("/catalog"):
                return httpx.Response(503)
            if request.url.path.startswith("/content"):
                return httpx.Response(200, html="<p>readable</p>")
            return rss("/content/wiki/result")
        client = self.client(handler, archive_url="http://archive", book_override="wiki")
        self.assertEqual((await client.get_kiwix_article("/content/wiki/test"))["content"], "readable")
        self.assertEqual((await client.search_wikipedia("test"))[0].title, "result")

    async def test_throttle_and_transport_do_not_retry_formats(self):
        async def handler(request):
            if request.url.path.startswith("/catalog"):
                return catalog("wikipedia_fr", "wikipedia_en")
            if len(self.requests) == 2:
                return httpx.Response(429)
            raise httpx.ReadTimeout("offline")
        client = self.client(handler)
        self.assertEqual((await client.get_book()).book_id, "wikipedia_en")
        for _ in range(2):
            self.assertEqual(await client.search_wikipedia("x"), [])
        self.assertEqual(len(self.requests), 3)


class ArticleFixtures(unittest.TestCase):
    def test_nested_boilerplate_and_visible_wrappers(self):
        page = """<article>Lead<!-- ignore --><div class="navbox"><div id="toc">noise</div>
        <script>hidden</script></div><div id="toc">noise</div>
        <aside>aside</aside><details><summary>Summary</summary><p>Value</p></details>
        <figure><figcaption>Caption</figcaption></figure><p>End<sup class="noprint">noise</sup></p>
        <footer>noise</footer></article>"""
        self.assertEqual(KiwixClient._extract_article(page)["content"],
                         "Lead\n\naside\n\nSummary\n\nValue\n\nCaption\n\nEnd")

    def test_strict_budget_including_missing_section_and_marker(self):
        page = "<h2>" + "Title " * 200 + "</h2><p>" + "X" * 2000 + "</p>"
        for section in [None, "Title", "missing"]:
            result = KiwixClient._extract_article(page, section=section, max_chars=500)
            self.assertTrue(result["truncated"])
            self.assertLessEqual(len(result["content"]), 500)
            self.assertTrue(result["content"].endswith("[truncated]"))


class PartialCatalogue(unittest.IsolatedAsyncioTestCase):
    async def test_missing_book_returns_empty_and_ambiguity_remains_explicit(self):
        async def handler(request):
            if request.url.host == "primary":
                raise httpx.ConnectTimeout("down")
            return catalog("mdwiki", "manual_a", "manual_b")
        with patch.dict(os.environ, {}, clear=True):
            client = KiwixClient("http://primary", archive_url="http://archive")
        client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.assertEqual(await client.search_wikipedia("x"), [])
        self.assertEqual(await client.search_kiwix("x", library="wiki"), [])
        with self.assertRaisesRegex(LookupError, "Ambiguous"):
            await client.search_kiwix("x", library="manual")

    async def test_absolute_delta_path_stays_local(self):
        client = KiwixClient()
        with patch.object(client, "_http", side_effect=AssertionError("unexpected request")):
            with self.assertRaises(LookupError):
                await client.get_kiwix_article("HTTPS://fixture.invalid/delta/notes/missing")

    def test_relative_directory_and_empty_article_path(self):
        results = KiwixClient._parse_suggest_json(
            [dict(path=p, value="Manual") for p in ("/content/wiki", "/content/wiki/", "manual/")],
            "/content/wiki", 3)
        self.assertEqual([r.path for r in results], ["/content/wiki/manual/"])


class ClientSetup(unittest.IsolatedAsyncioTestCase):
    async def test_reuse_context_without_sharing_cookie_state(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(
            httpx, "create_ssl_context", wraps=httpx.create_ssl_context
        ) as create:
            client = KiwixClient("https://fixture.invalid")
            async with client._http() as first:
                first.cookies.set("fixture", "one")
            async with client._http() as second:
                self.assertNotIn("fixture", second.cookies)
            create.assert_called_once_with()
            self.assertTrue(first.is_closed and second.is_closed)


class ReconciledDiscovery(unittest.IsolatedAsyncioTestCase):
    async def test_direct_fallback_does_not_hide_archive_on_next_search(self):
        calls = []

        async def handle(request):
            host, path = request.url.host, request.url.path
            calls.append((host, path))
            if path.startswith("/catalog"):
                return httpx.Response(503) if host == "primary" else catalog("mdwiki")
            if path.startswith("/content"):
                return httpx.Response(200, html="<main>Readable</main>")
            return rss("/content/mdwiki/Result")

        client = KiwixClient("http://primary", archive_url="http://archive")
        client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))
        self.assertEqual((await client.get_kiwix_article("/content/notes/Guide"))["content"], "Readable")
        self.assertNotIn(("archive", "/catalog/v2/entries"), calls)
        self.assertEqual((await client.search_kiwix("Guide", "medical"))[0].title, "Result")
        self.assertEqual(calls[-1], ("archive", "/search"))

    async def test_archive_direct_path_after_cold_primary_failure(self):
        for status in (404, 503, None):
            async def handle(request):
                if request.url.host == "primary":
                    if not status:
                        raise httpx.ConnectError("offline")
                    return httpx.Response(status)
                if request.url.path.startswith("/catalog"):
                    return catalog("guide")
                return httpx.Response(200, html="<main>Available</main>")

            client = KiwixClient("http://primary", archive_url="http://archive")
            client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))
            article = await client.get_kiwix_article("/content/guide/Note")
            self.assertEqual(article["content"], "Available")
            self.assertEqual(article["url"], "http://archive/content/guide/Note")
