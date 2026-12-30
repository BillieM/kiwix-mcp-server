import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from kiwix_mcp.client import KiwixBook, KiwixClient, SearchResult

# Importing the server must never open a developer's own database in tests.
with patch.dict(os.environ, KIWIX_DELTA_DB="none"):
    from kiwix_mcp import server


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def test_overlay_requires_explicit_path(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "is_file", return_value=True):
            self.assertIsNone(server._resolve_delta_db_path())

    @unittest.skipUnless(importlib.util.find_spec("kiwix_delta"), "optional kiwix-delta package")
    async def test_overlay_provenance_and_article_sections(self):
        from kiwix_delta import DeltaStore, OverlayClient

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(tmp) / "delta.db"
        with DeltaStore(db) as writer:
            writer.upsert_document(
                doc_id="manual", source_id="test", library="local", title="Manual",
                path="/delta/local/manual", content="## Start\nNew manual\n## End\nDone",
            )
        base = KiwixClient()
        with patch.dict(os.environ, KIWIX_DELTA_DB=str(db)):
            overlay = server._build_overlay_client(base)
        self.assertIsInstance(overlay, OverlayClient)
        self.addCleanup(overlay.store.close)
        zim = SearchResult("Old manual", "/content/ifixit_2026-08/A", "old", "ifixit_2026-08")
        with patch.object(server, "_client", overlay), patch.object(base, "search_kiwix", AsyncMock(return_value=[zim])):
            if hasattr(overlay, "list_delta_libraries"):
                with patch.object(server._base_client, "list_libraries", AsyncMock(return_value=[])):
                    local, = json.loads(await server.list_libraries())
                    self.assertEqual((local["book_id"], local["count"]), ("local", 1))
            hits = json.loads(await server.search_kiwix("manual"))
            self.assertEqual([h["origin"] for h in hits], ["delta", "zim"])
            self.assertEqual(hits[1]["fetched_at"], "2026-08")
            article = await server.get_kiwix_article(hits[0]["path"], section="Start")
            self.assertIn("Origin: delta", article)
            self.assertIn("Available sections: Start, End", article)
            self.assertIn("New manual", article)
            self.assertNotIn("Done", article)

    async def test_without_overlay(self):
        base = KiwixClient()
        with patch.dict(os.environ, KIWIX_DELTA_DB="none"):
            self.assertIs(server._build_overlay_client(base), base)
        books = [KiwixBook(name, f"/content/{name}", name) for name in ("wikipedia_en", "gutenberg")]
        with patch.object(server._base_client, "list_libraries", AsyncMock(return_value=books)):
            self.assertEqual([b["book_id"] for b in json.loads(await server.list_libraries())],
                             ["wikipedia_en", "gutenberg"])

    async def test_bad_optional_index_is_untouched(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        base = KiwixClient()
        for name, data in [("missing", None), ("empty", b""), ("corrupt", b"invalid")]:
            path = root / name
            if data is not None:
                path.write_bytes(data)
            with patch.dict(os.environ, KIWIX_DELTA_DB=str(path)):
                self.assertIs(server._build_overlay_client(base), base)
            self.assertEqual(path.read_bytes() if path.exists() else None, data)
        with patch.object(base, "_http", side_effect=AssertionError("unexpected request")):
            with self.assertRaises(LookupError):
                await base.get_kiwix_article("/delta/notes/absent")

    async def test_limit_before_overlay_dispatch(self):
        backend = AsyncMock()
        backend.search_kiwix.return_value = []
        backend.search_wikipedia.return_value = []
        with patch.object(server, "_client", backend):
            await server.search_kiwix("test", limit=99)
            await server.search_wikipedia("test", limit=0)
        self.assertEqual(backend.search_kiwix.await_args.kwargs["limit"], 25)
        self.assertEqual(backend.search_wikipedia.await_args.kwargs["limit"], 1)

    @unittest.skipUnless(importlib.util.find_spec("kiwix_delta"), "optional kiwix-delta package")
    async def test_offline_delta_catalog_and_backfill_budget(self):
        from kiwix_delta import DeltaStore
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "notes.db"
        with DeltaStore(db) as store:
            store.upsert_document(doc_id="demo", source_id="s", library="notes",
                                  title="Demo", path="/delta/notes/demo", content="Scope")
        for raw, expected in [("invalid", 2), ("nan", 2), ("0.5", .5)]:
            with patch.dict(os.environ, KIWIX_DELTA_DB=str(db), KIWIX_DELTA_BACKFILL_TIMEOUT=raw):
                client = server._build_overlay_client(KiwixClient())
            self.addCleanup(client.store.close)
            self.assertEqual(client.backfill_timeout, expected)
            with patch.object(server, "_client", client):
                self.assertEqual(json.loads(await server.list_delta_libraries()),
                                 [{"library": "notes", "documents": 1}])

    @unittest.skipUnless(importlib.util.find_spec("kiwix_delta"), "optional kiwix-delta package")
    async def test_slow_optional_catalog_preserves_primary_and_caches(self):
        import asyncio
        import httpx
        from kiwix_delta import DeltaStore
        from test_client import catalog, rss
        db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "notes.db"
        with DeltaStore(db) as store:
            store.upsert_document(doc_id="note", source_id="s", library="wikipedia_en",
                                  title="Manual", path="/delta/wikipedia_en/note", content="Scope")
        calls = []

        async def fixture(request):
            calls.append((request.url.host, request.url.path))
            if request.url.host == "archive":
                await asyncio.Event().wait()
            if request.url.path.startswith("/catalog"):
                return catalog("wikipedia_en")
            return rss("/content/wikipedia_en/Scope")

        base = KiwixClient("http://primary", archive_url="http://archive")
        base._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(fixture))
        with patch.dict(os.environ, KIWIX_DELTA_DB=str(db), KIWIX_DELTA_BACKFILL_TIMEOUT="0.2"):
            client = server._build_overlay_client(base)
        self.addCleanup(client.store.close)
        for _ in range(3):
            hits = await client.search_wikipedia("Scope")
            self.assertEqual([h.origin for h in hits], ["delta", "zim"])
        self.assertEqual(calls.count(("archive", "/catalog/v2/entries")), 1)
        self.assertEqual(calls.count(("primary", "/search")), 3)
        self.assertIsNone(base._deadline.get())
    def test_invalid_overlay_home(self):
        base = KiwixClient()
        with patch.dict(os.environ, KIWIX_DELTA_DB="~nonexistentkiwixuser/db"):
            self.assertIs(server._build_overlay_client(base), base)

    def test_section_header_budget(self):
        rendered = server._format_article({
            "title": "Title", "path": "Path", "url": "URL", "content": "Body",
            "available_sections": ["x" * 1000] * 100,
        })
        self.assertLessEqual(len(rendered.split("Available sections: ")[1].splitlines()[0]), 500)
        self.assertTrue(rendered.endswith("…\n\nBody"))

    async def test_overlay_limits(self):
        for search in (server.search_kiwix, server.search_wikipedia):
            for requested, expected in ((30, 25), (0, 1), (10, 10)):
                with patch.object(server, "_client") as overlay:
                    method = AsyncMock(return_value=[])
                    setattr(overlay, search.__name__, method)
                    await search("manual", limit=requested)
                    self.assertEqual(method.await_args.kwargs["limit"], expected)

    async def test_delta_library_listing(self):
        books = [KiwixBook("zim", "/content/zim", "Original")]
        records = [{"id": name, "name": name, "count": 2, "source": "delta"} for name in ("zim", "local")]
        with patch.object(server._base_client, "list_libraries", AsyncMock(return_value=books)):
            with patch.object(server, "_client", object()):
                self.assertEqual(len(json.loads(await server.list_libraries())), 1)
            with patch.object(server, "_client") as overlay:
                overlay.list_delta_libraries.return_value = records
                rows = json.loads(await server.list_libraries())
                self.assertEqual([row["book_id"] for row in rows], ["zim", "local"])
                self.assertEqual(rows[0]["title"], "Original")
                self.assertEqual(rows[1]["content_prefix"], "/delta/local")
                self.assertEqual(rows[1]["count"], 2)

    async def test_local_inventory_error_preserves_zim_listing(self):
        import sqlite3
        books = [KiwixBook("zim", "/content/zim", "Manual")]
        with patch.object(server._base_client, "list_libraries", AsyncMock(return_value=books)):
            with patch.object(server, "_client") as overlay:
                overlay.list_delta_libraries.side_effect = sqlite3.OperationalError("busy")
                self.assertEqual([r["book_id"] for r in json.loads(await server.list_libraries())], ["zim"])
