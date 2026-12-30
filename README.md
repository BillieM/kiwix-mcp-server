# Kiwix MCP Server

**Paired release 0.1.1** · [Download both wheels together](https://github.com/BillieM/kiwix-mcp-server/releases/tag/v0.1.1). For overlay search, install both in a fresh environment and switch them together. Older Delta builds can silently fall back to ZIM-only search. Keep a consistent database backup before opening an older index for writing.

An unofficial [Model Context Protocol](https://modelcontextprotocol.io/) server for searching a Kiwix library and reading selected articles over stdio. It queries your existing Kiwix HTTP server, so the books can stay on a separate machine. With a local Kiwix server and a local MCP client, searches can run offline.

## Install

Start a Kiwix server such as `kiwix-serve` with at least one ZIM book. Check that its catalog is reachable at `http://127.0.0.1:8080/catalog/v2/entries`, or substitute your own URL. Use Python 3.11 or newer.

```sh
git clone https://github.com/BillieM/kiwix-mcp-server.git kiwix-mcp
cd kiwix-mcp
python3 -m venv .venv
.venv/bin/python -m pip install .
```

Alternatively, run `uv sync --locked` to use the checked-in dependency versions.

### Install and verify both projects offline

From the MCP checkout, use a **new** destination with an existing parent. The two committed Git revisions are built as wheels. The script ignores uncommitted source edits and refuses to replace an existing environment.

```sh
tools/verify_offline.sh --install "$PWD/.venv" ../kiwix-delta-overlay
```

For a disposable check, omit `--install "$PWD/.venv"`. This requires Git, tar, uv, a local Python with SQLite FTS5 (defaults to 3.12, override with `TEST_PYTHON`), and a uv cache containing the locked runtime packages and the Hatchling and setuptools build dependencies. A new virtual environment is sufficient. An empty dependency cache will fail offline. No network fallback is enabled. The current probe runs against both installed packages outside their source trees, using temporary notes, mock HTTP and the real console scripts. Only use this with trusted checkouts.

A failed retained install can leave a partial destination. Use a fresh directory for another attempt. To roll back, point the MCP client back at its previous executable. Keep the two projects paired. The server requires a Delta reader that supports read-only mode and scoped backfill. With an incompatible older Delta it falls back to Kiwix alone.

## Connect your MCP client

Replace the command below with the absolute path to the installed executable. The client launches the process and communicates through standard input and output.

```json
{
  "mcpServers": {
    "kiwix": {
      "command": "/absolute/path/to/kiwix-mcp/.venv/bin/kiwix-mcp",
      "env": { "KIWIX_BASE_URL": "http://127.0.0.1:8080" }
    }
  }
}
```

Try asking your client to list installed libraries, search for “solar eclipse” and read the first result. If the search returns nothing, check the catalog and the book's search support. An unreachable server can also produce empty results.

| Tool | Example use |
| --- | --- |
| `list_libraries` | Discover book IDs, titles and summaries. |
| `list_delta_libraries` | List active local library names and document counts without querying Kiwix. |
| `search_kiwix` | Pass `query`, optional `library` and `limit` (1–25). |
| `get_kiwix_article` | Pass the returned path as `title_or_path`. Use `section` to extract part of an article and `max_chars` to cap output. |
| `search_wikipedia`, `get_wikipedia_article` | Search or read the default Wikipedia book. |

Use a book ID to target one library. The groups `coding`, `science`, `repair`, `general`, `medical` and `survival` interleave matching libraries. The default `all` search uses the primary server and filters out Stack Overflow, Gutenberg, Survivor Library and Khan Academy. Request those books explicitly.

## Optional settings

- `KIWIX_BASE_URLS` lists comma-separated primary mirrors in order of preference. It takes precedence over `KIWIX_BASE_URL`. Transport errors and HTTP 5xx responses trigger failover.
- `KIWIX_ARCHIVE_URL` adds a separate book collection. If the same book ID appears on both servers, the primary wins.
- `KIWIX_BOOK` selects the default Wikipedia book by ID.

To include changing documents or selected Wikipedia updates, install [Kiwix Delta](https://github.com/BillieM/kiwix-delta-overlay) into the same environment. From the MCP checkout run the following commands.

```sh
git clone https://github.com/BillieM/kiwix-delta-overlay.git ../kiwix-delta
.venv/bin/python -m pip install ../kiwix-delta
.venv/bin/kiwix-delta --db "$PWD/notes.db" sync-local /path/to/notes --ext .md
```

Add `KIWIX_DELTA_DB` with the absolute path to `notes.db` to your client's environment and restart the server. Check for `origin: delta` on an indexed result. The overlay is disabled by default. Without the package or a usable database, the server falls back to Kiwix alone. Reinstall the optional package after a fresh `uv sync`.

**Privacy** — Queries can reach your configured servers. The MCP client can read matching documents and file paths and may send them to its model provider. Only connect libraries and indexes you intend to share with that client.

## Offline behavior

- Primary mirrors are ordered. A broken or empty catalogue can fall through to another mirror. A usable archive can still serve its own books when primary discovery fails. Explicit primary article paths and the configured default book can work without a catalogue.
- Each origin refreshes independently after ten minutes. A failed refresh can reuse a previous snapshot up to one hour from its last success and retries after 30 seconds. These caches hold metadata only and disappear on restart. When neither catalogue is usable, listing reports an error. If the primary catalogue is available but has no Wikipedia book, `search_wikipedia` raises a lookup error. With only an archive snapshot and no Wikipedia match it returns an empty list. Explicit selectors in `search_kiwix` return an empty list for missing books. Ambiguous selectors still need an explicit ID.
- Per-attempt timeouts cover the whole HTTP request, including slow bodies. Non-final mirrors and the optional archive have a three-second ceiling. The last primary defaults to 30 seconds. The process reuses its TLS trust configuration after first use. Restart to pick up a changed trust store.
- A full page of distinct Delta matches needs no server request. Partial pages wait up to two seconds for additional hits by default. Set `KIWIX_DELTA_BACKFILL_TIMEOUT` to a positive finite number of seconds to tune this trade-off. Slow backends can leave partial pages. Queries with no local results use normal backend timeouts. Missing local paths do not become ZIM queries.
- Use `list_delta_libraries` to check whether the optional index opened. An empty list can mean an empty, missing, invalid or disabled index. The server sees committed in-place updates. Restart after creating or replacing an index file.

## Offline tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use HTTP fixtures and temporary databases. The overlay integration test runs when Kiwix Delta is installed. No books or model credentials are included.

## License

[MIT](LICENSE) © 2026 BillieM. This independent project is not affiliated with the Kiwix team.

See the [offline verification report](docs/offline-verification.md) for the paired revisions, reproducible timings, limitations and rollback checks.
