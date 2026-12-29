import asyncio
import os
import unittest
from unittest.mock import patch

import httpx

from kiwix_mcp.client import DEFAULT_BASE_URL, KiwixClient


def catalog(*ids):
    entries = "".join(
        f'<entry><title>Title for {book}</title><link type="text/html" href="/content/{book}/"/></entry>'
        for book in ids
    )
    return httpx.Response(200, text=f'<feed xmlns="http://www.w3.org/2005/Atom">{entries}</feed>')


def rss(*paths):
    items = "".join(
        f"<item><title>{path.split('/')[-1]}</title><link>{path}</link><description>info</description></item>"
        for path in paths
    )
    return httpx.Response(200, text=f"<rss><channel>{items}</channel></rss>")


ARTICLE = """
<main><h1>Manual</h1><p>Intro text<sup class="reference">noise</sup></p>
<table class="infobox"><tr><th>Year</th><td>2020</td></tr></table>
<section><div class="mw-heading"><h2>Installation<span class="mw-editsection">edit</span></h2></div>
<p>Start here</p><h3>First steps</h3><ul><li>One</li></ul><pre>echo hello</pre></section>
<div class="navbox"><h2>Ignore</h2></div><h2>Maintenance</h2>
<table><tr><th>Name</th><th>Value</th></tr><tr><td>Size</td><td>40</td></tr></table></main>
"""


class FilteringTests(unittest.TestCase):
    def test_internal_paths_and_real_articles(self):
        blocked = [
            "diy.stackexchange/questions/tagged/tiles",
            "askubuntu/questions/tagged/apt_page%3D2",
            "superuser/questions/active_page=2",
            "stackoverflow/users/15/someone",
            "electronics.stackexchange/%75sers/15",
            "iFixit_en_all/Item/Battery",
            "wiki/_assets_/logo", "wiki/Category%3AFood",
        ]
        for path in blocked:
            with self.subTest(path=path):
                self.assertTrue(KiwixClient._is_internal_path("Hit", "/content/" + path))
        for path in ("diy.stackexchange/questions/123", "ifixit/Guide/Repair", "other/Item/A",
                     "wikipedia_en/Front_page=2"):
            self.assertFalse(KiwixClient._is_internal_path("Hit", "/content/" + path))
        self.assertFalse(KiwixClient._is_internal_path("Category:Food", "/Category:Food", "category:food"))

    def test_parse_html_atom_and_suggest(self):
        html = """<ul class="results"><li><a href="/content/ifixit/Item/b">B</a></li>
        <li><a href="/content/ifixit/Guide/a">A</a><cite>Good</cite></li></ul>"""
        hits = KiwixClient._parse_search_html(html, "", 1)
        self.assertEqual([(h.title, h.snippet) for h in hits], [("A", "Good")])
        atom = """<feed xmlns="http://www.w3.org/2005/Atom">
        <entry><title>Hidden</title><link href="users/42"/></entry>
        <entry><title>Good</title><link href="questions/42"/></entry></feed>"""
        self.assertEqual(KiwixClient._parse_search_xml(atom, "/content/askubuntu", 1)[0].title, "Good")
        suggestions = [{"value": "Hidden", "path": "questions/tagged/test_page%3d3"},
                       {"value": "Good", "path": "questions/42"}]
        self.assertEqual(KiwixClient._parse_suggest_json(suggestions, "/content/askubuntu", 1)[0].title, "Good")

    def test_article_tables_boilerplate_and_truncation(self):
        parsed = KiwixClient._extract_article(ARTICLE)
        for text in ["- **Year**: 2020", "| Size | 40 |", "echo hello", "- One"]:
            self.assertIn(text, parsed["content"])
        for text in ["noise", "Ignore", "edit"]:
            self.assertNotIn(text, parsed["content"])
        clipped = KiwixClient._extract_article("<p>" + "a" * 600 + "</p>", max_chars=500)
        self.assertTrue(clipped["truncated"])
        self.assertIn("[truncated]", clipped["content"])


class ClientTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, {}, clear=True))
        self.calls = []

    def client(self, handler, **kwargs):
        async def record(request):
            self.calls.append(request)
            return await handler(request)
        client = KiwixClient(**kwargs)
        client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(record))
        return client

    async def test_configuration_precedence(self):
        self.assertEqual(DEFAULT_BASE_URL, "http://127.0.0.1:8080")
        self.assertEqual(KiwixClient().base_urls, [DEFAULT_BASE_URL])
        self.assertEqual(KiwixClient().archive_url, "")
        os.environ.update(KIWIX_BASE_URL="https://backup/", KIWIX_BASE_URLS=" , ")
        self.assertEqual(KiwixClient().base_urls, ["https://backup"])
        os.environ.update(KIWIX_BASE_URLS="https://one/, https://two, ", KIWIX_ARCHIVE_URL="https://archive/")
        self.assertEqual(KiwixClient().base_urls, ["https://one", "https://two"])
        self.assertEqual(KiwixClient().archive_url, "https://archive")
        self.assertEqual(KiwixClient(base_url="https://explicit").base_url, "https://explicit")
        self.assertEqual(KiwixClient(archive_url="").archive_url, "")

    async def test_aliases_exact_ids_and_ambiguity(self):
        expected = {
            "MDN": "developer.mozilla.org", "wiki": "wikipedia_en",
            "mechanics": "mechanics.stackexchange.com", "military-med": "irp.fas.org_en_military-medicine",
            "engineering": "engineering.stackexchange", "networkengineering": "networkengineering.stackexchange",
            "lowtech": "solar.lowtechmagazine", "cdc": "wwwnc.cdc.gov", "cd3wd": "cd3wdproject",
            "medicalsciences": "medicalsciences.stackexchange", "nhs": "nhs.uk_en_medicines",
            "cooking": "cooking.stackexchange", "ready": "www.ready.gov", "python": "devdocs_en_python",
            "security": "security.stackexchange", "3dprint": "3dprinting.stackexchange",
            "archwiki": "archlinux", "ham": "ham.stackexchange",
        }

        async def handle(request):
            return catalog(*(v + "_2026-12" for v in expected.values()), "based.cooking", "foss.cooking")
        client = self.client(handle)
        for alias, prefix in expected.items():
            with self.subTest(alias=alias):
                self.assertEqual((await client.resolve_book(alias)).book_id, prefix + "_2026-12")
        self.assertEqual((await client.resolve_book("/based.cooking/")).book_id, "based.cooking")
        with self.assertRaisesRegex(LookupError, "Ambiguous"):
            await client.resolve_book("stackexchange")
        with self.assertRaisesRegex(LookupError, "not found"):
            await client.resolve_book("missing")
        self.assertEqual(len(self.calls), 1)

    async def test_group_concurrency_interleaving_and_ownership(self):
        active = set()
        ready = asyncio.Event()
        a, b, c = "mechanics.stackexchange_en", "ifixit_en", "diy.stackexchange_en"

        async def handle(request):
            host = request.url.host
            if request.url.path.startswith("/catalog/"):
                return catalog(a, b, "networkengineering.stackexchange", "wikipedia_en") if host == "main" else catalog(b, c)
            book = request.url.params["books.name"]
            self.assertEqual(host, "archive" if book == c else "main")
            active.add(book)
            if len(active) == 3:
                ready.set()
            await asyncio.wait_for(ready.wait(), 1.0)
            return rss(f"/content/{book}/users/2", f"/content/{book}/first", f"/content/{book}/first",
                       f"/content/{book}/next", f"/content/{book}/last")
        client = self.client(handle, base_url="https://main", archive_url="https://archive")
        hits = await client.search_kiwix("brakes", " RePair ", 5)
        self.assertEqual(active, {a, b, c})
        self.assertEqual([h.library for h in hits], [a, b, c, a, b])
        self.assertEqual([h.title for h in hits], ["first"] * 3 + ["next"] * 2)
        self.assertEqual(len({h.path for h in hits}), 5)
        self.assertEqual(await client.search_kiwix("brakes", "science"), [])

    async def test_domains_and_archive_opt_in(self):
        groups = {"medical": "mdwiki_en", "survival": "www.ready.gov",
                  "coding": "stackoverflow.com_en", "science": "libretexts.org_en_bio",
                  "general": "wikipedia_en"}
        giants = ["stackoverflow.com_en", "gutenberg_en", "survivorlibrary_en", "khanacademy_en"]

        async def handle(request):
            if request.url.path.startswith("/catalog/"):
                return catalog(*groups.values(), *giants[1:])
            book = request.url.params.get("books.name")
            if book:
                return rss(f"/content/{book}/one")
            return rss(*(f"/content/{b}/big" for b in giants), "/content/mdwiki_en/specialist")
        client = self.client(handle)
        hits = await client.search_kiwix("x", limit=1)
        self.assertEqual([h.title for h in hits], ["specialist"])
        for group, book in groups.items():
            self.assertEqual([h.library for h in await client.search_kiwix("x", group)], [book])
        for alias, book in zip(("stackoverflow", "gutenberg", "survivorlibrary", "khanacademy"), giants):
            self.assertEqual((await client.search_kiwix("x", alias))[0].library, book)

    async def test_ordered_transport_and_server_failure_on_all_endpoints(self):
        os.environ["KIWIX_BASE_URLS"] = "https://down, https://broken, https://working"

        async def handle(request):
            if request.url.host == "down":
                self.assertLessEqual(request.extensions["timeout"]["connect"], 3.0)
                raise httpx.ConnectTimeout("offline")
            if request.url.host == "broken":
                return httpx.Response(503)
            if request.url.path.startswith("/catalog/"):
                return catalog("mdwiki_en")
            if request.url.path == "/search":
                return rss("/content/mdwiki_en/Test")
            return httpx.Response(200, html=ARTICLE)
        client = self.client(handle)
        hit, = await client.search_kiwix("x", "mdwiki")
        article = await client.get_kiwix_article(hit.path)
        self.assertEqual(article["url"], "https://working/content/mdwiki_en/Test")
        self.assertEqual([r.url.host for r in self.calls], ["down", "broken", "working"] * 3)

    async def test_404_does_not_fail_over_and_legacy_namespace_works(self):
        async def handle(request):
            if "/A/" in request.url.path:
                return httpx.Response(200, html=ARTICLE)
            return httpx.Response(404)
        os.environ["KIWIX_BASE_URLS"] = "https://main,https://other"
        client = self.client(handle, book_override="wikipedia_en")
        article = await client.get_kiwix_article("Two words")
        self.assertEqual(article["path"], "/content/wikipedia_en/A/Two_words")
        self.assertEqual([r.url.host for r in self.calls], ["main", "main"])

    async def test_unreachable_and_malformed_archive(self):
        for failure in ("timeout", "badxml", "http", "after_catalog"):
            async def handle(request):
                if request.url.host == "archive":
                    if failure == "after_catalog" and request.url.path.startswith("/catalog/"):
                        return catalog("mdwiki_en")
                    if failure == "http":
                        return httpx.Response(502)
                    if failure == "badxml":
                        return httpx.Response(200, text="<invalid")
                    raise httpx.ConnectError("offline")
                if request.url.path.startswith("/catalog/"):
                    return catalog("medlineplus_en")
                return rss("/content/medlineplus_en/article")
            with self.subTest(failure=failure):
                client = self.client(handle, archive_url="https://archive")
                self.assertEqual([h.title for h in await client.search_kiwix("test", "medical")], ["article"])

    async def test_archive_direct_path_alias_and_nested_sections(self):
        async def handle(request):
            if request.url.path.startswith("/catalog/"):
                return catalog("gutenberg_en") if request.url.host == "archive" else catalog("wikipedia_en")
            self.assertEqual(request.url.host, "archive")
            return httpx.Response(200, html=ARTICLE)
        client = self.client(handle, archive_url="https://archive")
        article = await client.get_kiwix_article("/content/gutenberg_en/Test", section="INSTALL")
        self.assertEqual(article["url"], "https://archive/content/gutenberg_en/Test")
        self.assertEqual(article["available_sections"], ["Installation", "First steps", "Maintenance"])
        self.assertIn("Start here", article["content"])
        self.assertIn("echo hello", article["content"])
        self.assertNotIn("Intro text", article["content"])
        self.assertNotIn("Maintenance", article["content"])
        child = await client.get_kiwix_article("Test", library="gutenberg", section="steps")
        self.assertNotIn("Start here", child["content"])
        self.assertIn("echo hello", child["content"])
        missing = await client.get_kiwix_article("Test", library="gutenberg", section="Absent")
        self.assertIn("not found", missing["content"])
        self.assertEqual(missing["available_sections"], article["available_sections"])

    async def test_archive_suggestions_after_empty_xml_and_html(self):
        async def handle(request):
            if request.url.path.startswith("/catalog/"):
                return catalog("stackoverflow.com_en") if request.url.host == "archive" else catalog("wikipedia_en")
            self.assertEqual(request.url.host, "archive")
            if request.url.path == "/search":
                return rss()
            return httpx.Response(200, json=[{"value": "Title", "path": "questions/42"}])
        client = self.client(handle, archive_url="https://archive")
        hit, = await client.search_kiwix("x", "coding")
        self.assertEqual(hit.path, "/content/stackoverflow.com_en/questions/42")
        self.assertEqual(len(self.calls), 5)

    async def test_invalid_article_paths_rejected_before_requests(self):
        async def unexpected(request):
            self.fail(str(request.url))
        client = self.client(unexpected)
        for path in (
            "/content/book/../admin", "/content/book/%2e%2E/admin",
            "/content/book/%252e%252e%252fadmin", "/content/book/a%5c..%5cb",
            "/content/a..b/Test", "/content/b!d/Test", "/content//Test", "/content/book",
            "/content/book/Test?query", "/content/book/Test#section", "/content/book/Test%0a",
            "/content/book/Test\n", "/catalog/v2/entries", "https://other/admin",
            "https://other/content/book/../admin", "//other/content/book/Test", "A/../x",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                await client.get_kiwix_article(path)
        self.assertEqual(self.calls, [])

    async def test_encoded_hash_and_question_titles_allowed(self):
        async def handle(request):
            if request.url.path.startswith("/catalog/"):
                return catalog("wikipedia_en")
            if request.url.raw_path in (b"/content/wikipedia_en/C%23", b"/content/wikipedia_en/A/C%23", b"/content/wikipedia_en/A/What%3F"):
                return httpx.Response(200, html=ARTICLE)
            return httpx.Response(404)
        client = self.client(handle, base_url="https://main")
        by_title = await client.get_wikipedia_article("C#")
        self.assertEqual(by_title["path"], "/content/wikipedia_en/C%23")
        by_encoded_path = await client.get_wikipedia_article("/content/wikipedia_en/A/C%23")
        self.assertEqual(by_encoded_path["path"], "/content/wikipedia_en/A/C%23")
        by_question = await client.get_wikipedia_article("What?")
        self.assertEqual(by_question["path"], "/content/wikipedia_en/A/What%3F")

    async def test_redirect_validation_every_hop(self):
        for location in ("https://other/content/book/end", "//localhost/content/book/end",
                         "http://main/content/book/end", "https://main:444/content/book/end",
                         "/admin", "/content/book/%2e%2e/end", "../book/end", "/content/book/end?q"):
            async def handle(request):
                return httpx.Response(302, headers={"Location": "middle" if request.url.path.endswith("/start") else location})
            self.calls.clear()
            client = self.client(handle, base_url="https://main")
            with self.subTest(location=location), self.assertRaises(ValueError):
                await client.get_kiwix_article("https://external/content/book/start")
            self.assertEqual([str(r.url) for r in self.calls],
                             ["https://main/content/book/start", "https://main/content/book/middle"])

    async def test_safe_redirect_and_loop_bound(self):
        async def handle(request):
            if request.url.path.endswith("/end"):
                return httpx.Response(200, html=ARTICLE)
            return httpx.Response(301, headers={"Location": "loop" if request.url.path.endswith("/loop") else "end"})
        client = self.client(handle, base_url="https://main")
        article = await client.get_kiwix_article("/content/book/start")
        self.assertEqual(article["path"], "/content/book/end")
        self.calls.clear()
        with self.assertRaises(httpx.TooManyRedirects):
            await client.get_kiwix_article("/content/book/loop")
        self.assertEqual(len(self.calls), 6)

    async def test_wikipedia_preference_and_absence(self):
        async def handle(request):
            return catalog(*ids)
        ids = ["ifixit", "wikipedia_fr", "wikipedia_en_all"]
        self.assertEqual((await self.client(handle).get_book()).book_id, "wikipedia_en_all")
        ids.pop()
        self.assertEqual((await self.client(handle).get_book()).book_id, "wikipedia_fr")
        ids.pop()
        with self.assertRaisesRegex(LookupError, "No Wikipedia"):
            await self.client(handle).search_wikipedia("x")
        self.assertEqual((await self.client(handle, book_override="ifixit").get_book()).book_id, "ifixit")

    async def test_direct_read_during_catalog_outage(self):
        for failure in ("503", "network"):
            async def handle(request):
                self.assertEqual(request.url.host, "main")
                if request.url.path.startswith("/catalog/"):
                    if failure == "network":
                        raise httpx.ConnectError("offline")
                    return httpx.Response(503)
                return httpx.Response(200, html=ARTICLE)
            client = self.client(handle, base_url="https://main", archive_url="https://archive")
            self.assertEqual((await client.get_kiwix_article("/content/book/Test"))["title"], "Manual")

    async def test_small_article_budget(self):
        async def handle(request):
            return httpx.Response(200, html=ARTICLE)
        client = self.client(handle)
        for budget in (0, 8, 32):
            article = await client.get_kiwix_article("/content/book/Test", max_chars=budget)
            self.assertLessEqual(len(article["content"]), budget)

    def test_direct_text_and_nested_wrappers(self):
        html = """<main><div>Direct text</div><details><p>More</p></details>
        <figure><figcaption>Caption</figcaption></figure><aside><blockquote>Quote</blockquote></aside>
        <!--noise--><script>noise</script><style>noise</style><div class="navbox">noise</div></main>"""
        self.assertEqual(KiwixClient._extract_article(html)["content"], "Direct text\n\nMore\n\nCaption\n\n> Quote")

    def test_many_sections_fit_article_budget(self):
        html = "".join(f"<h2>{i}{'x' * 100}</h2><p>Text</p>" for i in range(100))
        for section in (None, "missing"):
            parsed = KiwixClient._extract_article(html, section=section, max_chars=500)
            self.assertEqual(len(parsed["sections"]), 100)
            self.assertLessEqual(len(parsed["content"]), 500)
            self.assertTrue(parsed["content"].endswith("[truncated]"))
