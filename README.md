# Kiwix MCP Server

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

## Offline tests

```sh
.venv/bin/python -m unittest discover -s tests -v
```

Tests use HTTP fixtures and temporary databases. The overlay integration test runs when Kiwix Delta is installed. No books or model credentials are included.

## License

[MIT](LICENSE) © 2026 BillieM. This independent project is not affiliated with the Kiwix team.
