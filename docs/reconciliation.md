# BIL-109 · Historical source reconciliation and offline release checks

## Decision

The exact source question is resolved. Review the **paired local branches** `bil-109/reconciled`. Both are two-parent integrations, with the original offline candidate first and the exact historical audit second. The original source checkouts and the completed `bil-109/offline` branches were left alone. There was no push, deployment or live verification. Keep the older [offline measurements](offline-verification.md) as a record of the first pass.

| Revision | MCP | Delta | Installed tests, MCP + Delta |
| --- | --- | --- | --- |
| Base | `1fdde5070f394c5030ea9e6e0a4ec09eb7b22558` | `5ab8c7ff1a2856f4628029a365eb75055c3160c5` | 15 + 12 |
| Audit | [871513b9](https://github.com/BillieM/kiwix-mcp-server/commit/871513b9a8e6cdff064c30e4e54336be434804c9) | [4d900821](https://github.com/BillieM/kiwix-delta-overlay/commit/4d9008216e7ed5c2935e26d544600501fb35f2a4) | 28 + 33 |
| Previous candidate | `abf98b4072dcbe60890704141e99f7dabd909553` | `67a6fd3ff43a670856be14388dd490e3db1d2b86` | 35 + 42 |
| Reconciled runtime | `e53cf845553622a4fdc05a0ce2c3bb80cb2ced80` | `4d357e950780d32988b99b027b1affa25b77cb71` | 51 + 65 |


The documented GitHub origins returned both full SHAs and their patches. Each isolated repository fetched just its named commit without tags. Git object checks passed. Each audit commit has exactly one parent, the corresponding base above. The stable patch IDs from base to audit are `947e7d8591e1809c479599aff52f4bd09c7b6a83` and `4b78ec8b45386ab9e8fc2ed84bd8a196416c07a6`, respectively. Both merge inputs remain reachable. This establishes the exact inputs without assuming anything about current production versions.

## What differs

* The previous candidate failed historical MCP checks for article paths, redirects, article budgets, library listing and catalogue behaviour. The historical Delta regression module could not import `matches_library`. A historical test adds its parent to Python's search path, which initially concealed that missing API. The verifier now runs detached test copies outside the source trees. Matrix runs also compare installed Python files with wheel members. All pre-release snapshots reported 0.1.0.
* The reconciled pair passes both unchanged candidate suites, all 33 unchanged historical Delta tests and 27 of 28 unchanged historical MCP tests. The one incompatible fixture touches an empty database and writes through the MCP reader. The combined suite seeds the same document with a separate writer before opening MCP and checks provenance and sections. Empty databases remain untouched. The 116 tests include this adapted fixture. They do not establish identical behaviour with the audit.
* An available primary catalogue without Wikipedia raises a lookup error for Wikipedia search. When only the archive is available and lacks Wikipedia, that search returns no hits. Direct primary content still works during an OPDS outage. If the primary also fails, the client tries the archive only after confirming book ownership. Tests cover transport failures, 404, 503, recovery on the next search and lost local inventory.
* Delta retains the audited migration, alias groups, sync ownership and bounded ingestion alongside read-only lookup, distinct ranking and selective snippets. The restored alias scan took about 29 ms per filtered query before caching. A 256-entry cache limited to selectors up to 256 characters avoids resolving the same aliases on every row.
* An audit writer, followed by a previous-candidate writer, followed by the audit writer left **five FTS rows for three documents** in a small reproduction. A legacy writer can change FTS IDs without repairing the mapping. The reconciled writer checks ownership in the write transaction and scans by document ID only for inconsistent mappings. Tests cover moved, missing and swapped IDs, including another document occupying the old row. This does not bulk-repair existing corruption.

## Wheel integration matrix

Each cell ran a fresh synthetic CLI sync, MCP stdio initialization, discovery, search, article readback and Wikipedia calls. The harness force-reinstalled local wheel pairs in one disposable locked environment, checked dependencies and verified the reader mode. It then rolled the merged installation back to audit and forward to merged, with fresh fixtures at each step.

| MCP ↓ / Delta → | Base | Audit | Previous candidate | Reconciled |
| --- | --- | --- | --- | --- |
| Base | Writable | Writable | Writable | Writable |
| Audit | Writable | Writable + list | Writable | Writable + list |
| Previous candidate | ZIM only | ZIM only | Read-only | Read-only |
| Reconciled | ZIM only | ZIM only | Read-only | Read-only + list |

“Writable” means the older MCP opened a writer-capable connection. “+ list” means the local library also appeared in the combined catalogue. The two newer MCP versions additionally provide a dedicated local inventory tool. **Four cells lost the overlay** because the old Delta constructors lack read-only support. All four still served the synthetic ZIM. The newer readers left the main database digest unchanged. A developer should check the expected local library and a known Delta result after changing wheels. A successful dependency check alone misses these differences.

## Offline failures and recovery

| Three-title body sync | Base | Audit | Previous candidate | Reconciled |
| --- | ---: | ---: | ---: | ---: |
| Calls on interrupted read | 3 | 3 | 1 | 1 |
| Calls on HTTP 429 | 3 | 1 | 1 | 1 |
| Calls on HTTP 503 | 3 | 3 | 1 | 1 |
| Forced catalogue refresh during outage | Error | Error | Last snapshot | Last snapshot |

All four retained the previous document and accepted the corrected revision on retry. All four fetched the new catalogue on forced recovery. The reconciled suites also cover stale expiry, cancellation, stalled optional discovery with primary results, checkpoint failure, missing and corrupt indexes, duplicate hits, file growth and concurrent writers. The paired probe starts five normal and two degraded stdio sessions per run. Only HTTP mocks and invented notes were used.

## Latency and resources

Linux, CPython 3.12.16, SQLite 3.55.0 with FTS5, uv 0.14.0 and cached wheels. Values are milliseconds, medians of three run medians. Each run used 31 warm samples after a warm-up, five cold process starts, five long-note samples and one index build. Cold means a new process with the fixture hook, without flushing OS caches. Startup rows are cumulative. Baseline and candidate order varied, with the merged runs taken afterwards. Small differences may reflect shared-host load. No real server latency, ZIM decompression, full-scale migration, disk pressure or production capacity was measured.

| Operation | Base | Audit | Previous candidate | Reconciled |
| --- | ---: | ---: | ---: | ---: |
| Stdio initialization | 631 | 650 | 605 | 596 |
| Through first search | 663 | 682 | 630 | 623 |
| Through first ZIM article | 721 | 745 | 719 | 713 |
| Warm Wikipedia search with client setup | 10.183 | 9.884 | 0.384 | 0.395 |
| Same search with mock transport | 0.286 | 0.297 | 0.270 | 0.285 |
| Extract 90 paragraphs | 5.328 | 5.479 | 2.314 | 2.329 |
| Index 512 notes | 82.94 | 59.42 | 56.24 | 62.05 |
| Common term | 0.900 | 1.117 | 1.226 | 1.179 |
| Common term filtered to notes | 0.957 | 28.281 | 1.439 | 1.547 |
| Unique term | 0.089 | 0.123 | 0.148 | 0.141 |
| Local path lookup | 0.0154 | 0.0225 | 0.0231 | 0.0233 |
| Eight local hits, 12 ms backend failure | 13.369 | 13.540 | 1.212 | 1.192 |
| One local hit, same failure | 12.403 | 12.426 | 12.511 | 12.479 |
| Partial page, explicit 4 ms budget | — | — | 4.488 | 4.394 |
| Repeated term in 96 long notes | 518.94 | 518.27 | 45.87 | 45.60 |

Reconciled run medians ranged from 588 to 597 ms for initialization, 0.387 to 0.401 ms for warm search and 45.41 to 46.65 ms for the repeated term. Median run p95 for warm search was 0.474 ms versus audit 10.129 ms. Full pages made zero backend calls versus 32 including warm-up. Sixteen concurrent cold catalogue readers made one request versus 16. Short unique lookups and initial indexing still cost more than the audit. The deliberately repetitive workload favors ranking IDs before generating eight snippets. The partial-page test budget is explicit, well below the 2 s MCP default.

Probe processes inherited a 64-descriptor limit, 512 MiB address-space limit, 16 MiB per-file limit and 60 s wall timeout per run. The median child peak RSS in KiB was 87,632 / 87,700 / 87,192 / 87,188 in table order, with the reconciled driver at 47,012 KiB. Main database sizes matched audit at 782,336 and 4,644,864 bytes, excluding sidecars. The previous candidate used 765,952 and 4,640,768 bytes. The caps apply to probes, excluding wheel builds.

## Reproduction and rollback

From this MCP checkout, with the isolated Delta checkout at `../d`, use the existing local Git objects and cached build dependencies. For the optional historical commands, create local refs from the table above named `base`, `audit`, `candidate` and `HEAD`. The script extracts committed trees. All checkouts must be trusted.

```sh
tools/verify_offline.sh ../d
tools/verify_offline.sh ../d audit audit
tools/verify_offline.sh ../d candidate candidate
tools/verify_offline.sh ../d base base
python3 -I tools/verify_matrix.py ../d
for ref in base audit candidate; do
    python3 -I ../d/tools/check_compatibility.py "$ref" HEAD
done
```

The Delta-only wheel passed all 65 tests under CPython 3.14.10 with warnings treated as errors. The combined 3.14 build stopped offline because the cached lxml 6.2.1 wheel for that interpreter was absent. Read-only digest, prior writer and resumed update/delete checks passed with all three older versions under 3.12 and 3.14. Those database checks use extracted source on a shared disposable index. The separate wheel matrix checks executable rollback and reinstalls.

For a retained test install, add `--install /new/unused/directory` before the Delta path. Keep the previous matched executables intact and select that pair together to roll back. Never assume the package version selects the right wheel. A writable open can migrate a legacy schema. Reverting executables cannot undo that migration or a sync. An exact data rollback requires a consistent pre-change database copy including committed WAL state. Avoid switching back and forth between active writers. For these checks the indexes were disposable. No real index, archive, configuration or service was changed.
