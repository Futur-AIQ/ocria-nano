# Performance

Measured on 13 December 2026 on a development Mac. **These numbers do not predict the speed of an x86
server.** Run the benchmark on the production hardware before you choose its size:

```bash
uv run --group load python -m tests.load.benchmark
```

| | |
|---|---|
| Processor | Apple M5 Pro (arm64), running on battery |
| Docker | 29.8.2, 18 processors, 7.7 GB of memory |
| Also running | 6 unrelated containers, mostly idle |
| Documents | Generated A4 scans at 300 DPI, 40 lines of clean English text per page |

The raw results are in [tests/load/results/](tests/load/results/). Every line of the scans in the first
test was read without a mistake, but clean, generated text says nothing about the accuracy on real
scans.

## Worker settings

Eight documents of 8 pages each, with the queue full and the model loaded. Values are the median of
three runs, with the lowest and highest in brackets.

| Containers | Jobs at once | Pages at once | Threads | Cores | Pages per second | Seconds per document | Peak memory |
|---|---|---|---|---|---|---|---|
| 1 | 1 | 1 | 1 | 1 | 0.85 (0.83-0.90) | 9.5 | 672 MB |
| **1** | **2** | **1** | **1** | **2** | **1.66 (1.66-1.72)** | **9.6** | **1178 MB** |
| 1 | 1 | 2 | 1 | 2 | 1.60 (1.58-1.66) | 5.0 | 1021 MB |
| 1 | 1 | 1 | 2 | 2 | 1.29 (1.28-1.35) | 6.2 | 645 MB |
| 1 | 4 | 1 | 1 | 4 | 3.18 (3.09-3.18) | 10.0 | 2185 MB |
| 2 | 2 | 1 | 1 | 4 | 3.11 (3.10-3.14) | 10.1 | 2368 MB |
| 1 | 2 | 2 | 1 | 4 | 2.99 (2.96-3.02) | 5.3 | 1786 MB |
| 1 | 1 | 4 | 1 | 4 | 2.79 (2.76-2.85) | 2.9 | 1420 MB |
| 1 | 1 | 1 | 4 | 4 | 1.71 (1.69-1.72) | 4.7 | 628 MB |

The default is in bold. "Jobs at once" is `OCR_WORKER_CONCURRENCY`, "pages at once" is
`OCR_PARALLEL_PAGES`, and "threads" is `OCR_THREADS`. Cores and jobs are for each container, except that
the cores column counts all containers.

What this means:

- **Add cores to get more pages per second.** From 1 to 4 cores, throughput grew 3.7 times.
- **Keep `OCR_THREADS` at 1.** Four threads used only 2.2 of their 4 cores.
- **To finish single documents sooner, raise `OCR_PARALLEL_PAGES`.** With 4 cores, 2 jobs of 2 pages each
  took half the time per document of 4 jobs of 1 page, for 6% less throughput. It does not help
  one-page documents.
- **One large container is as fast as two small ones.** Several containers are still useful: if one
  dies, the others go on.
- Keep jobs x pages x threads no higher than `WORKER_CPUS`.

## Load

Simulated applications submit a document, ask for its status every 0.5 seconds, download the result,
and pause for up to 1 second. One worker with the default settings, 120 seconds per test. No request
failed. Times are in milliseconds.

**Scans of 2 pages.** The OCR worker is the limit:

| Users | Pages per second | Worker cores used | Upload to result: average | P95 | P99 | Queue wait: average | P95 | OCR: average |
|---|---|---|---|---|---|---|---|---|
| 1 | 0.65 | 0.76 | 2571 | 2584 | 2584 | 7 | 10 | 2268 |
| 2 | 1.27 | 1.52 | 2586 | 3084 | 3084 | 5 | 9 | 2389 |
| 10 | 1.66 | 1.99 | 11126 | 12000 | 12000 | 8468 | 9400 | 2392 |

With 10 users the worker is fully used. More users then only wait longer; OCR itself does not get
slower, and submitting still took 19 ms on average. "Upload to result" is rounded up to the next
status request.

**Small CSV files,** which need no OCR. The API is the limit:

| Users | Jobs per second | Requests per second | API cores used | Submit: average | P95 | P99 | Status: average | P95 | P99 |
|---|---|---|---|---|---|---|---|---|---|
| 10 | 10 | 29 | 0.14 | 13 | 20 | 33 | 5 | 8 | 12 |
| 50 | 49 | 146 | 0.48 | 17 | 27 | 200 | 5 | 9 | 33 |
| 200 | 92 | 276 | 1.00 | 649 | 1100 | 1400 | 269 | 560 | 780 |

At about 276 requests per second, the API uses its whole core and becomes slow. It is one process, so
raising `API_CPUS` does not help. OCR needs so much more time that this limit matters only for a very
large number of workers or status requests.

Memory stayed below 201 MB for the API and 1128 MB for the worker.

## Long documents

| | |
|---|---|
| 200 pages, one page at a time (two runs of the stack tests) | 238 and 243 s |
| Peak memory for 200 pages: 1-bit at 300 DPI, 1-bit at 600 DPI, colour at 300 DPI | 1.2 to 1.3 GB, with 4 pages at once |

Memory was measured once for each kind of scan, separately from the benchmark.

While the 200-page document was read, another client's five short jobs finished within 60 seconds.

**Check the time limit on slower processors.** A document may take 600 seconds
(`OCR_TIMEOUT_SECONDS`). On a processor that is 2.5 times slower than this one, 200 pages would reach
it. Raise it, raise `OCR_PARALLEL_PAGES`, or lower `MAX_PAGES`.
