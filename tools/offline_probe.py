"""Installed-wheel smoke test and microbenchmark. No live Kiwix endpoint or books."""
import asyncio
import json
import math
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import tempfile
import time

import httpx
from kiwix_delta import DeltaStore, OverlayClient
from kiwix_mcp.client import KiwixClient

BIN = Path(sys.executable).parent
BOOK = "wikipedia_en_2026-08"
CAT = '<feed xmlns="http://www.w3.org/2005/Atom">' + "".join(
    f'<entry><title>{name}</title><link type="text/html" href="/content/{name}/"/></entry>'
    for name in [BOOK, *(f"manual_{i}" for i in range(21))]
) + "</feed>"
RSS = f"<rss><channel><item><title>Orbital</title><link>/content/{BOOK}/Orbital</link></item></channel></rss>"
PAGE = "<main><h1>Orbital</h1>" + "<p>The telescope orbits Earth.</p>" * 90 + "</main>"


def summary(samples):
    ordered = sorted(samples)
    return dict(n=len(samples), median_ms=round(statistics.median(samples), 4),
                p95_ms=round(ordered[math.ceil(.95 * len(samples)) - 1], 4))


async def stdio(tmp, db):
    # Intercept the installed process at the HTTP transport. Deny unexpected connects.
    hook = tmp / "sitecustomize.py"
    hook.write_text("""
import sys
def offline(event, args):
    if event in ('socket.connect', 'socket.getaddrinfo'):
        raise AssertionError('unexpected network access')
sys.addaudithook(offline)
import httpx
async def fixture(self, request):
    assert request.url.host == "fixture.invalid"
    if request.url.path == '/catalog/v2/entries':
        return httpx.Response(200, text=%r)
    if request.url.path == '/search':
        return httpx.Response(200, text=%r)
    if request.url.path.startswith('/content/'):
        return httpx.Response(200, html=%r)
    return httpx.Response(404)
httpx.AsyncHTTPTransport.handle_async_request = fixture
""" % (CAT, RSS, PAGE))
    env = dict(HOME=str(tmp), PATH=os.defpath, PYTHONPATH=str(tmp), PYTHONNOUSERSITE="1",
               KIWIX_BASE_URL="http://fixture.invalid", KIWIX_DELTA_DB=str(db))
    start = time.perf_counter()
    proc = await asyncio.create_subprocess_exec(
        BIN / "kiwix-mcp", stdin=-1, stdout=-1, cwd=tmp, env=env)
    seq = 0

    async def rpc(method, params, notify=False):
        nonlocal seq
        seq += 1
        obj = dict(jsonrpc="2.0", method=method, params=params)
        if not notify:
            obj["id"] = seq
        proc.stdin.write(json.dumps(obj).encode() + b"\n")
        await proc.stdin.drain()
        if not notify:
            while True:
                line = await asyncio.wait_for(proc.stdout.readline(), timeout=10)
                assert line, "premature stdio exit"
                response = json.loads(line)
                if response.get("id") == seq:
                    assert "error" not in response, response
                    return response["result"]

    async def call(name, **args):
        result = await rpc("tools/call", dict(name=name, arguments=args))
        assert not result.get("isError"), result
        return result["content"][0]["text"]

    try:
        await rpc("initialize", dict(protocolVersion="2025-11-25", capabilities={},
                                     clientInfo=dict(name="offline-probe", version="1")))
        await rpc("notifications/initialized", {}, True)
        elapsed = (time.perf_counter() - start) * 1000
        tools = {t["name"] for t in (await rpc("tools/list", {}))["tools"]}
        assert {"list_libraries", "search_kiwix", "get_kiwix_article"} <= tools
        assert len(json.loads(await call("list_libraries"))) == 22
        hits = json.loads(await call("search_kiwix", query="telescope"))
        assert [h["origin"] for h in hits] == ["delta", "zim"], hits
        for hit, text in zip(hits, ("cabinet seven", "orbits Earth")):
            article = await call("get_kiwix_article", title_or_path=hit["path"])
            assert text in article and "Origin: " + hit["origin"] in article
    finally:
        proc.stdin.close()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise
    assert proc.returncode == 0
    return elapsed


async def measure(fn, validate, n=31):
    samples = []
    for _ in range(n + 1):
        start = time.perf_counter()
        result = await fn()
        samples.append((time.perf_counter() - start) * 1000)
        assert validate(result), result
    return summary(samples[1:])


async def run(tmp):
    db = tmp / "index.db"
    docs = tmp / "notes"
    docs.mkdir()
    (docs / "guide.md").write_text("# Observatory\n\nThe telescope is in cabinet seven.\n")

    def cli(*args):
        return json.loads(subprocess.check_output(
            [BIN / "kiwix-delta", "--db", db, *args, "--json"], cwd=tmp, timeout=10))

    assert cli("sync-local", docs, "--ext", ".md")["updated"] == 1
    assert cli("sync-local", docs, "--ext", ".md")["skipped"] == 1
    assert cli("search", "telescope")[0]["title"] == "Observatory"
    report = {"stdio_init": summary([await stdio(tmp, db) for _ in range(5)])}
    calls = []

    async def handle(req):
        calls.append(req.url.path)
        if req.url.path.startswith("/catalog"):
            await asyncio.sleep(.002)
            return httpx.Response(200, text=CAT)
        if req.url.path == "/search":
            return httpx.Response(200, text=RSS)
        return httpx.Response(200, html=PAGE)

    client = KiwixClient(base_url="http://fixture.invalid", archive_url="")
    client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))
    report["catalogue"] = await measure(lambda: client.list_libraries(force_refresh=True), lambda r: len(r) == 22)
    report["cached"] = await measure(client.list_libraries, lambda r: len(r) == 22)
    calls.clear()
    client = KiwixClient(base_url="http://fixture.invalid", archive_url="")
    client._http = lambda: httpx.AsyncClient(transport=httpx.MockTransport(handle))
    batch = await asyncio.gather(*(client.list_libraries() for _ in range(16)))
    assert all(len(b) == 22 for b in batch)
    report["requests_for_16_readers"] = len(calls)
    report["search"] = await measure(lambda: client.search_wikipedia("orbital"), lambda r: r[0].title == "Orbital")
    report["article"] = await measure(lambda: client.get_kiwix_article(f"/content/{BOOK}/Orbital"),
                                     lambda r: r["content"].count("orbits Earth") == 90)

    class Offline:
        attempts = 0

        async def search_kiwix(self, **kw):
            self.attempts += 1
            await asyncio.sleep(.012)
            raise TimeoutError

    with DeltaStore(db) as store:
        start = time.perf_counter()
        for i in range(512):
            store.upsert_document(doc_id=f"{i:04}", source_id="demo", library="notes", title=f"Guide {i}",
                                  path=f"/delta/notes/{i}", content=f"orbit guide marker{i} " * 16,
                                  updated_at="2026-01-01T00:00:00Z")
        report["index_512_ms"] = round(1000 * (time.perf_counter() - start), 2)
        backend = Offline()
        overlay = OverlayClient(store, backend)
        local = OverlayClient(store)

        async def timed(name, fn, check):
            report[name] = await measure(fn, check)

        await timed("fts_common", lambda: local.search_kiwix("orbit"), lambda r: len(r) == 8)
        await timed("fts_one", lambda: local.search_kiwix("marker321"), lambda r: r[0].title == "Guide 321")
        await timed("lookup", lambda: local.get_kiwix_article("/delta/notes/321"), lambda r: r["title"] == "Guide 321")
        await timed("full_delta_page", lambda: overlay.search_kiwix("orbit"), lambda r: len(r) == 8)
        report["full_page_backend_calls_including_warmup"] = backend.attempts
        await timed("partial_delta_page", lambda: overlay.search_kiwix("marker321"), lambda r: len(r) == 1)
    report["database_bytes"] = db.stat().st_size
    report["peak_self_rss"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    report["peak_child_rss"] = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return report


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        print(json.dumps(asyncio.run(run(Path(root))), indent=2))
