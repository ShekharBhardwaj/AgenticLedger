# History performance

Measured on 15 December 2026 with an Apple M3 Max, 64 GiB of memory,
Python 3.12 and PostgreSQL 16 in local Docker. The [raw observations](benchmark-history.json)
compare the baseline `991933f` (before), the history changes in `9144d65`
(after) and the build with pricing, recovery and replay evaluation (final).
All three used the same driver. These development-machine measurements
are useful for comparing queries. Production throughput depends on hardware,
payload size, contention, enabled policies and provider latency.

## Reproduce

Use the development dependencies with the SQLite and PostgreSQL extras.
Run from a clean shell without proxy configuration or custom pricing.
For PostgreSQL, point `BENCHMARK_PG_DSN` at a **disposable** database.
The driver creates and drops a unique schema for each test. Leave that
variable unset for a temporary SQLite database. No provider key is needed.

```sh
python scripts/benchmark_history.py --seed 10000 --calls 2000
python scripts/benchmark_history.py --seed 100000
python scripts/benchmark_history.py --seed 1000000
```

For a baseline checkout, copy both `scripts/benchmark_history.py` and
`scripts/loadtest.py` into its scripts directory. Each size runs in a fresh
process. Each database contains 40 calls per session and 80 per run, two
models, ten agents and four teams. Timestamps are 7.8 seconds apart. The
million-row history spans about 90 days. Bulk inserts are outside the timers.
Each request runs through the ASGI app once to warm up, then three times
for a median. Capture uses a mock upstream in a separate empty database and
checks that all 2,000 calls plus warmup persisted.

## Page latency

Warm medians in milliseconds. Lists include 50 rows and exact counts.
The old endpoints at one million calls returned only the newest 5,000 keys
per list and missed both oldest matches. The new ones returned 25,000
sessions, 12,500 runs and both oldest matches.

| Database | Calls | Sessions before | Sessions after | Runs before | Runs after |
|---|---:|---:|---:|---:|---:|
| SQLite | 10,000 | 6.15 | 2.93 | 7.49 | 3.54 |
| SQLite | 100,000 | 55.51 | 9.59 | 79.39 | 11.64 |
| SQLite | 1,000,000 | 437.32 | 72.98 | 851.87 | 82.73 |
| PostgreSQL | 10,000 | 9.61 | 5.27 | 12.04 | 8.35 |
| PostgreSQL | 100,000 | 45.78 | 23.17 | 101.24 | 34.96 |
| PostgreSQL | 1,000,000 | 328.41 | 58.62 | 673.51 | 77.03 |

| At one million calls | SQLite before | SQLite after | PostgreSQL before | PostgreSQL after |
|---|---:|---:|---:|---:|
| Oldest run detail, ms | 79.33 | 0.67 | 132.31 | 5.14 |
| Oldest session detail, ms | 1.33 | 1.72 | 3.07 | 4.27 |
| Common text with model filter, ms | 1.70 | 5.39 | 7.51 | 3.53 |
| Rare text with agent filter, ms | 272.87 | 291.43 | 1,049.90 | 352.73 |
| 30-day report, ms | 1,045.77 | 841.61 | 1,113.65 | 974.80 |
| Peak Python process RSS, MiB | 201.8 | 80.7 | 78.1 | 66.0 |
| Storage, MiB | 224.5 | 259.6 | 285.1 | 379.4 |

RSS includes the benchmark and client. SQLite lives in that process.
PostgreSQL runs separately and its server memory is excluded. Storage
measures the SQLite file or PostgreSQL call relation including indexes.

## Capture and tradeoffs

| Database | Concurrency | Calls/s before | Calls/s after | p95 before, ms | p95 after, ms |
|---|---:|---:|---:|---:|---:|
| SQLite | 1 | 1,462.5 | 1,250.0 | 0.78 | 0.95 |
| SQLite | 32 | 3,124.9 | 2,797.8 | 10.89 | 12.25 |
| PostgreSQL | 1 | 558.9 | 525.9 | 3.27 | 3.08 |
| PostgreSQL | 32 | 2,235.2 | 2,044.0 | 21.58 | 24.29 |

The composite indexes cost space and write work. Reserve room for index
builds and schedule the first connection during a quiet period on large
ledgers. Capture throughput fell in this run. Recheck on representative
traffic before sizing a deployment. SQLite substring search can still scan
the full history. Exact counts group keys on each request and reports scan
the selected window. SQLite's percentile calculation holds one group's
latencies on its database worker. Profile those workloads before choosing
a refresh rate.

To page forward, keep the same filters and send `X-Next-Cursor` back as the
`cursor` parameter. A page uses a single database snapshot. A cursor orders
by last activity and then by ID. Newer inserts do not push duplicates into
the next page. Refresh the first page to see new or reactivated work.
Authorization is checked afresh on every request.

## Final verification

After the pricing, recovery and replay changes, all six history workloads
returned complete counts and found both oldest records. At one million
calls, the API counted 25,000 sessions and 12,500 runs. Each page carried 50 results.

| Metric | SQLite | PostgreSQL |
|---|---:|---:|
| Sessions, ms | 75.48 | 59.25 |
| Runs, ms | 88.85 | 78.38 |
| Oldest run detail, ms | 0.65 | 6.89 |
| 30-day report, ms | 881.64 | 983.53 |
| Peak Python process RSS, MiB | 81.3 | 66.2 |
| Seeded history storage, MiB | 261.9 | 379.4 |
| Separate capture test, 32 clients, calls/s | 2,660.9 | 1,955.9 |
| Capture p95, ms | 13.00 | 24.65 |

With 32 clients the final capture rate was about 15% lower on SQLite
and 12% lower on PostgreSQL than the baseline. The capture test includes
the extra indexes and recording price evidence. The bulk history fixture
uses the same minimal rows throughout, so its size excludes the price
snapshots and larger request and response bodies typical of new captures.
