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
