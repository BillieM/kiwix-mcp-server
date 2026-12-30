# Offline verification and handoff

> Historical first pass. See [source reconciliation and wheel matrix](reconciliation.md) for the recovered commits, revised schema and current results.

## Source and scope

The MCP source baseline was `1fdde5070f394c5030ea9e6e0a4ec09eb7b22558` and the Delta baseline was `5ab8c7ff1a2856f4628029a365eb75055c3160c5`. These matched the local public-source repositories and their cached upstream refs. The older companion projects with shorter names are independent histories.

Historical audit notes described 28 MCP and 33 Delta tests at `871513b9a8e6cdff064c30e4e54336be434804c9` and `4d9008216e7ed5c2935e26d544600501fb35f2a4`. Neither object was available in the local source repositories or their backup mirrors. There was no remote fetch. The baseline reproduced here has **15 MCP and 12 Delta tests**. Do not assume this change contains or supersedes every earlier audit fix. Reconcile the histories and rerun the checks before any adoption.

Both local branches are named `bil-109/offline`. The measured candidate pair was MCP `10d4de61df401848cf32dfa82640f1a3db1f1fdc` and Delta `64d822275911a724488cda6066d8b01dba3e740d`. Later documentation and the compatibility script do not affect the runtime. No deployment, publication, real archive, remote service or production configuration was involved.

## Reproduce

From this MCP checkout with the Delta checkout beside it, adjust the first line for the directory name. The shell script prints the probe and both source commits to stderr and the measurements to stdout. It builds committed trees in temporary directories. All runs used the same probe and fresh Python 3.12.16 environments, uv 0.14.0, cached dependencies, Linux and SQLite FTS5. The build backends come from the available cache. The runtime lock does not pin them.

```sh
delta=../kiwix-overlay-bil109
tools/verify_offline.sh "$delta" 1fdde50 5ab8c7f
tools/verify_offline.sh "$delta" 10d4de6 64d8222
python3 -I "$delta/tools/check_compatibility.py" 5ab8c7f 64d8222
```

Run the pair in order, then in reverse order, then in order again. Each invocation tests MCP alone, installs Delta, checks dependencies and runs both installed suites. The real console scripts index and resync a synthetic note and exchange MCP messages over stdio. The probe replaces HTTP transport in the subprocess and blocks outbound connects. It also starts servers against a missing and a corrupt index and checks that ZIM-only reads still work without altering either path.

The 22 catalogue entries are invented. MockTransport isolates request logic for catalogue, search and article runs. The additional client setup comparison preserves normal HTTP client construction but intercepts the transport before I/O. There is no measurement of TLS handshakes, network latency or ZIM decompression. A fixed 2 ms catalogue wait and 12 ms failed backend response are simulated. Search timings omit one warm-up. Each run has 31 samples per operation except five fresh stdio launches, five repeated-term searches and one 512-document index build. Startup includes the fixture hook. The two cumulative startup measurements include discovery and search, then one Delta and one ZIM article. The candidate measures a read-only database connection. The older implementation only supported writable connections.

## Results

Values are milliseconds, reported as the median of three run medians with the range of those medians. These ranges describe variation on a shared machine. They are not confidence intervals. The probe also emits nearest-rank p95 per run, which is the maximum for five samples.

| Operation | Baseline | Candidate |
| --- | ---: | ---: |
| Stdio initialize | 658 (644–661) | 642 (599–679) |
| Through first search | 693 (675–696) | 670 (624–707) |
| Through first ZIM article | 752 (734–755) | 763 (713–802) |
| Refresh catalogue | 2.81 (2.71–2.88) | 2.76 (2.75–2.77) |
| Cached catalogue | 0.0003 (0.0003–0.0003) | 0.0003 (0.0003–0.0003) |
| Warm Wikipedia search with client setup | 10.22 (10.14–10.26) | 0.391 (0.384–0.439) |
| Wikipedia search via MockTransport | 0.290 (0.286–0.297) | 0.275 (0.274–0.278) |
| Article with 90 paragraphs | 5.28 (5.09–5.45) | 2.34 (2.27–2.64) |
| Index 512 notes | 83.48 (83.26–84.55) | 57.75 (56.84–60.99) |
| Local common term | 0.911 (0.900–0.912) | 1.264 (1.216–1.375) |
| Local unique term | 0.090 (0.088–0.090) | 0.148 (0.148–0.154) |
| Local path lookup | 0.0155 (0.0151–0.0156) | 0.0231 (0.0227–0.0238) |
| Eight local hits with failing backend | 13.37 (13.32–13.40) | 1.35 (1.21–1.39) |
| One local hit with failing backend | 12.43 (12.37–12.43) | 12.50 (12.46–12.50) |
| Same partial page with explicit 4 ms budget | unavailable | 4.41 (4.39–4.43) |
| Frequent stem in 96 long notes, eight hits | 522.83 (520.00–525.39) | 45.49 (45.44–46.42) |

All six clean installations and all 42 stdio launches passed. Through the full check including builds, suites and probes, baseline runs took 15.22–15.77 seconds and candidate runs 12.14–13.31 seconds. Three candidate tests skip when Delta is absent. With both wheels present 35 MCP and 42 Delta tests passed without skips. The Delta wheel separately passed all 42 tests with Python 3.14.10 and warnings treated as errors. The 3.14 MCP environment could not be built offline because the cached lxml 6.2.1 wheel was missing for that interpreter.

Sixteen simultaneous cold readers issued 16 catalogue calls before and one after. Every full Delta page avoided the backend, down from 32 calls including warm-up per run. Ordinary partial pages still need a response or timeout. The 4 ms case demonstrates a deliberately short test budget. MCP defaults to two seconds and reserves part of that time for primary search. The median of run p95s for warm search with setup was 10.59 ms before and 0.59 ms after. For a full page it was 13.49 and 1.46 ms.

Median peak child RSS was 90,076 versus 87,180 KiB on Linux. The driver peaked at 46,772 versus 46,844 KiB. Main database sizes were identical at 765,952 and 4,640,768 bytes for the short and repeated-term fixtures respectively, excluding SQLite sidecars. No live memory, disk or network measurements are implied.

## Decisions and remaining limits

- Use locked uv sync for runtime dependencies, then install both local wheels without dependency resolution. Exporting a requirements file and reinstalling needed index metadata missing from this offline cache. A clean environment still needs cached build and runtime dependencies. The check does not prove a fresh download or a byte-identical build.
- Keep catalogue metadata in memory with bounded stale reuse and separate origin retries. A cancelled refresh never publishes half a snapshot. Reuse the TLS context per client while closing each HTTP client and its cookie jar. This saves setup cost without requiring a persistent pool or sharing cookies. The HTML parser loads on demand. Startup ranges overlap and first HTML use pays the deferred import cost.
- A grouped CSS selector took about as long as repeated selectors on a nested synthetic page. One traversal retained the exclusions and cut article time. On first insert, avoid deleting a nonexistent key from the unindexed FTS column. Updates and deletions still scan that column. No permanent row-ID schema migration was introduced.
- Ranking IDs before generating snippets avoids computing expensive excerpts for rows discarded by sorting. Local common and unique term latency increased by 0.35 and 0.06 ms respectively on short notes. Path lookup increased by about 0.008 ms. This trade-off retains row checks, deterministic ordering, distinct-result pagination and the large repeated-term improvement. The heavy case deliberately gives later documents higher tie priority. It is not representative of all collections.
- Independent reviews identified malformed rows, duplicate suppression, overbroad matching, missing-book inconsistency, URL handling, a deadline conflict, interrupted sync bodies and legitimate family aliases. The suites cover those repairs, including three searches with a stalled archive and healthy primary. A separate comparison of 200 query/filter/limit combinations on each Python version matched pre-ranking output. Twenty seeded groups of twelve overlapping mock searches propagated four cancellations each without stranded requests.
- Read-only mode sees committed WAL updates. It may use SQLite sidecars. It does not repair a corrupt database, remove orphan rows or follow a file replacement automatically. A missing optional store falls back to Kiwix. An unavailable server can still yield no search results. No inference about real archive health, mirror compatibility, live credentials or production capacity is warranted.

## Rollback

The disposable command leaves the existing environment alone. With a retained install, select the prior pair of executables or build the baseline pair in another **new** directory by adding `--install /new/path` before the Delta argument. No service needs to change for these tests. The database compatibility check confirms that the previous reader can use candidate updates and inserts in a temporary index. It also verifies the digest after a read-only query. It does not reverse user-initiated content changes. To discard the code changes, use the original checkouts or the two baseline revisions. The work lives only on the local review branches.
