"""Compare bounded offline failures using an installed Kiwix pair."""
import asyncio
from http.client import IncompleteRead
import json
import sys
from unittest.mock import Mock

import httpx
from kiwix_delta import DeltaStore, HttpResponse, WikipediaDeltaFetcher
from kiwix_mcp.client import KiwixClient


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo"):
        raise AssertionError("unexpected network access")


def sync_recovery():
    counts = {}
    for name, failure in [
        ("interrupted", IncompleteRead(b"partial")),
        ("throttled", HttpResponse(429, {"Retry-After": "15"}, b"")),
        ("unavailable", HttpResponse(503, {}, b"")),
    ]:
        with DeltaStore(":memory:") as store:
            transport = Mock(return_value=HttpResponse(200, {"ETag": '"1/a"'}, b"<p>Original</p>"))
            fetcher = WikipediaDeltaFetcher(store, transport=transport)
            assert fetcher.sync_titles(["Test"], check_revids=False).updated == 1
            transport.reset_mock()
            transport.side_effect = [failure] * 3
            stats = fetcher.sync_titles(["Test", "More", "Last"], check_revids=False)
            assert stats.errors and store.search("Original")[0].revid == "1"
            counts[name] = transport.call_count
            transport.side_effect = [HttpResponse(200, {"ETag": '"2/b"'}, b"<p>Changed</p>")]
            assert fetcher.sync_titles(["Test"], check_revids=False).updated == 1
            assert not store.search("Original") and store.search("Changed")[0].revid == "2"
    return counts


async def catalog_recovery():
    requests = []

    async def catalog(req):
        requests.append(req.url.path)
        if len(requests) == 2:
            raise httpx.ConnectError("synthetic outage")
        book = "old" if len(requests) == 1 else "new"
        return httpx.Response(200, text=(
            '<feed xmlns="http://www.w3.org/2005/Atom"><entry><title>Guide</title>'
            f'<link type="text/html" href="/content/{book}/"/></entry></feed>'
        ))

    client = KiwixClient("http://fixture.invalid", archive_url="")
    client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(catalog))
    assert (await client.list_libraries())[0].book_id == "old"
    try:
        books = await client.list_libraries(force_refresh=True)
        assert [b.book_id for b in books] == ["old"]
        behavior = "stale"
    except (httpx.HTTPError, RuntimeError) as exc:
        behavior = type(exc).__name__
    assert (await client.list_libraries(force_refresh=True))[0].book_id == "new"
    assert len(requests) == 3
    return behavior


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Enable assertions for verification")
    sys.addaudithook(offline)
    print(json.dumps({"requests_before_retry": sync_recovery(),
                      "catalog_during_outage": asyncio.run(catalog_recovery())}))
