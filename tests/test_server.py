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
        from kiwix_delta import OverlayClient

        tmp = self.enterContext(tempfile.TemporaryDirectory())
        db = Path(tmp) / "delta.db"
        db.touch()
        base = KiwixClient()
        with patch.dict(os.environ, KIWIX_DELTA_DB=str(db)):
            overlay = server._build_overlay_client(base)
        self.assertIsInstance(overlay, OverlayClient)
        self.addCleanup(overlay.store.close)
        overlay.store.upsert_document(
            doc_id="manual", source_id="test", library="local", title="Manual",
            path="/delta/local/manual", content="## Start\nNew manual\n## End\nDone",
        )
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
