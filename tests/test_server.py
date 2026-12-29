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
