# OCR microservice: implementation plan

Last updated: 13 December 2026

An independent REST service that accepts documents, runs OCR in the background with LiteParse and
OCRia-nano, and returns text, Markdown, structured JSON or layout data. Any application can use it
with an API key.

| Phase | Scope | Status |
|---|---|---|
| 1 | Foundation | Done, not committed |
| 2 | Jobs API | Done, not committed |
| 3 | OCR engine | Done, not committed |
| 4 | Worker and job lifecycle | Done, not committed |
| 5 | Hardening and monitoring | Done, not committed |
| 6 | Concurrency and performance | Done, not committed |
| 7 | Documentation | Done, not committed |

## 1. Confirmed decisions

Confirmed on 12 December 2026. Limits and retention stay configurable.

| Topic | Decision |
|---|---|
| Organisation size | Under $2M in prior-year revenue and in total funding |
| Use | Internal evaluation only, until the licence question in section 2 is settled |
| Deployment | x86 Linux with Docker Compose |
| Largest document | 50 MB and 200 pages |
| Retention | Uploads 1 day, results 7 days; job records stay |
| Password-protected PDFs | Supported through an optional `password` field |
| Volume and speed | No target; phase 6 measures what is possible |
| Test documents | Public and generated samples only |

## 2. Risks

### Blocking production: the model licence

LiteParse is Apache-2.0, but the OCRia-nano weights have their own licence. Without a commercial
licence from LlamaIndex, it does not allow:

- **Use by larger organisations:** more than $2M in prior-year revenue or in total funding. This
  counts your employer or any organisation you are affiliated with. Confirmed as not applying here.
- **Any "Competing Service", whatever the organisation's size.** The definition covers OCR and
  document-parsing APIs that compete with LlamaParse. **Still open:** this service is an OCR API, so
  being under $2M does not settle it. Offering it to people outside the organisation raises the risk.

Internal evaluation and benchmarking are allowed. **Get written confirmation from LlamaIndex before
production.** The fallback is Tesseract, which LiteParse includes: set `OCR_BACKEND=tesseract`, and
build the worker with `OCR_MODEL=none` to leave the weights out. Expect lower quality: in our tests
it could not read scans that were upside down or turned to one side.

### Other risks

| Risk | Response |
|---|---|
| A sideways scan with only a few lines loses its text without an error (LiteParse issue #771). Full pages were read correctly at every angle | The result has a `LITTLE_TEXT_FOUND` warning for image pages with under 10 characters. Longer garbled text is not detected |
| A very large page uses a lot of memory: 2 GB for a page of 100 by 100 inches | Each process that opens a document may use 3 GB. The worker container has its own limit (phase 5) |
| DOC and RTF files have no checksums, so garbled bytes inside them can end up in the result | None possible; newer formats are checked |
| LiteParse is marked beta, and 2.23.3 was released on 9 December 2026 | Pin the version and run a regression set before every upgrade |
| Recognition is about 1.75x slower on x86 processors without VNNI instructions, according to the LiteParse source | Check the production processor; benchmark on that hardware |
| SeaweedFS runs as a single node without replication | Back up its volume, or point the S3 settings at a managed store |

## 3. What the analysis found

The repository was empty apart from tool configuration, so there was no code to reuse. Conventions
follow the neighbouring `po-extractor` project: Python 3.12, uv, ruff and pytest.

### Versions

| Component | Version | Notes |
|---|---|---|
| LiteParse | 2.23.3 | Pinned exactly |
| LibreOffice | 26.8 | From Debian, so it follows security updates |
| OCRia-nano | 1.5.0 | About 60 MB, CPU only, files checked by SHA-256 |
| Python | 3.12 | |
| PostgreSQL / Redis / SeaweedFS | 18.7 / 8.8.6 / 4.57 | Images pinned by digest |

### Supported formats

- **Read by LiteParse itself:** PDF, JPG, PNG, TIFF, GIF, BMP and WebP.
- **Converted to PDF with LibreOffice first:** DOC, DOCX, DOCM, PPT, PPTX, PPTM, ODT, ODP and RTF.
- **Read directly as tables, without LiteParse:** XLS, XLSX, XLSM, ODS, CSV and TSV. Printing a
  spreadsheet cuts long values at the edge of their column and shows wide numbers as `###`, so the
  text would be lost before LiteParse sees it.
- **Rejected: SVG.** A test SVG made LiteParse read another file on the worker, so one client could
  read another's document.

### LiteParse behaviour that shapes the design

| Behaviour | Source | Response |
|---|---|---|
| One parse gives text, Markdown, blocks and bounding boxes | Tested | Run OCR once and store every format |
| A document that exceeds its time limit has its process killed and replaced | Tested | Use this for the per-document timeout |
| A 3-page TIFF returned only page 1, without an error | Tested | Convert every TIFF frame to a PDF page first |
| `max_pages` cuts a document short without an error | Tested | Count pages first and reject documents over the limit |
| LibreOffice keeps running after a conversion timeout | Issue #751 | Run the conversion ourselves and kill its whole process group |
| The password is set per parser, not per document | Source code | Decrypt the PDF before parsing |
| Confidence exists only for text read by OCR | Source code | Return `null` for digital text |
| Markdown leaves out what looks like a page header or footer | Tested | Turn this off: it removed whole tables and could remove an invoice number |
| Merged table cells are reported without the rows and columns they span | Source code | Markdown has the spans; the JSON schema says that it does not |
| Text inside pictures and diagrams is missing from `blocks` | Tested | The schema says so; `text` and `text_items` have it |
| The language is detected automatically and cannot be restricted | Documentation | `en` is validated by the API but does not change recognition |

## 4. Architecture

```
Client ──> FastAPI ──┬──> PostgreSQL   job state (source of truth)
                     ├──> SeaweedFS    uploads and results, over the S3 API
                     └──> Redis ─────> Celery workers ──> LiteParse + OCRia-nano
                     Maintenance process ──> lost-job recovery, file retention
```

### Technology choices

| Choice | Reason |
|---|---|
| SeaweedFS instead of MinIO | MinIO's open-source edition is archived, its Docker Hub images are gone, and its last binary release has unpatched security issues. Only the S3 API is used, so the store can be replaced |
| PostgreSQL as the source of truth | A Redis message only says that a job is waiting; the worker picks the job in PostgreSQL. A lost or repeated message cannot lose a job or run it twice at once |
| A small maintenance process instead of Celery beat | It recovers jobs even when Redis is down or every worker is busy |
| LiteParse's process pool | It enforces a hard timeout, and a crash stays inside one process |
| psycopg 3 | One driver for the asynchronous API and the synchronous workers |

### Job flow

1. The API checks the key, limits, size and file signature, stores the file, records the job as
   `QUEUED` and tells the workers through Redis.
2. A worker claims the job that has waited longest, so only one worker can win. It renews its claim
   while it works. If it dies, the claim ends and another worker gets the job.
3. The worker converts the file if needed, counts pages, runs OCR once and stores all formats.
4. The job becomes `COMPLETED`, or `FAILED` with an error code.

```
QUEUED ──> PROCESSING ──> COMPLETED
   │            ├───────> FAILED
   │            └───────> QUEUED      (worker lost or temporary failure, up to the retry limit)
   └──> CANCELLED
```

### Request concurrency and OCR capacity are different

- **Incoming requests:** the API accepts at least 10 submissions at once.
- **Active OCR jobs:** `worker containers × OCR_WORKER_CONCURRENCY`. Other jobs wait in the queue.

Each worker process starts with one page at a time and one ONNX Runtime thread, so that processes
do not compete for processor cores. Phase 6 confirmed that this gives the most pages per second;
`PERFORMANCE.md` has the comparison.

## 5. API

All `/api/v1` endpoints need an `X-API-Key` header. A job that belongs to another client returns
404, the same as a job that does not exist.

| Endpoint | Purpose | Main responses |
|---|---|---|
| `POST /api/v1/ocr/jobs` | Submit a document | 202; 200 for a repeated submission; 409, 413, 415, 422, 429, 503 |
| `GET /api/v1/ocr/jobs` | List own jobs, with paging and a status filter | 200 |
| `GET /api/v1/ocr/jobs/{job_id}` | Job status | 200, 404 |
| `GET /api/v1/ocr/jobs/{job_id}/result` | OCR result | 200; 202 while pending; 409 if failed or cancelled; 410 once deleted |
| `DELETE /api/v1/ocr/jobs/{job_id}` | Cancel a queued job | 200; 409 if it already started or finished |
| `GET /health` | The process is running (built) | 200 |
| `GET /health/ready` | Dependencies respond (built) | 200, 503 |
| `GET /metrics` | Prometheus metrics, on port 9100 and for the internal network only | 200 |

**Submission fields** (multipart): `file`, `output_format` (`text`, `markdown`, `json` or `layout`),
`language` (`en`) and optional `password`. An `Idempotency-Key` header prevents duplicates: the same
key and file return the original job, and the same key with a different file, format or language
returns 409.

**Result format:** the format chosen at submission is the default. `?format=` returns another one
without running OCR again.

**JSON result:** a versioned schema with document metadata, pages, text, blocks, tables, bounding
boxes, confidence where it exists, and warnings. Missing values are `null`, never estimated.

## 6. Proposed defaults

All are configurable. The values for work that has not started are starting points to be tested.

| Setting | Default |
|---|---|
| Upload size / pages | 50 MB / 200 pages |
| Conversion time limit | 2 minutes |
| OCR time limit per document | 10 minutes |
| Pixels per image / cells per spreadsheet | 100 million / 500,000 |
| Attempts for temporary failures | 3 |
| Requests per client | 60 per minute |
| Queued jobs per client / in total | 100 / 1000 |
| Jobs at once per worker container | 2 |
| Retention | Uploads 1 day, results 7 days |

Corrupt, empty, password-protected without a password, and oversized documents fail at once and are
not retried.

## 7. Phases

Tests run at the end of every phase, and the next phase starts only after your approval. Nothing is
committed to git unless you ask.

### Phase 1: foundation (done)

- Settings, JSON logging with redaction, error format, request IDs and health checks.
- Tables for clients, API keys and jobs, with a migration.
- Docker Compose with the API, worker, PostgreSQL, Redis and SeaweedFS.

**Verified:** 26 tests pass, and the stack starts and reports healthy. The worker has no internet
access and reaches only the S3 port of SeaweedFS. Stored files survived a clean restart and a forced
kill; power loss was not tested.

### Phase 2: jobs API (done)

- API keys: create and revoke from the command line; store only keyed hashes.
- The five job endpoints, with paging, filtering and cancellation.
- Streamed uploads with size, extension, MIME type and content checks, and safe file names.
- Idempotency, per-client rate limits and queue limits.

**Verified:** 119 tests pass. One client cannot see another's jobs; a file whose content does not
match its type is rejected; and 10 simultaneous duplicates create one job. On the running stack, 10
simultaneous uploads of 50 MB were all accepted. Type checks were tried on files made by other
programs for every format except PPT, ODS, ODP, DOCM and PPTM.

**Behaviour to know about:**

- Jobs stay `QUEUED`: they are sent to the workers from phase 4, when there is a task to run them.
- If Redis is down, requests are not rate limited. The queue limits still apply.
- The rate limit counts per clock minute, so a client can send up to twice its limit around the
  change of a minute.

### Phase 3: OCR engine (done)

- LiteParse, LibreOffice, the model weights and fonts in the worker image.
- Page counting, TIFF and Office conversion, PDF decryption, time limits and cleanup.
- The versioned JSON schema, and all four formats from one parse.

**Verified:** 143 unit and integration tests and 40 OCR tests pass. The OCR tests run in the worker
image without a network and cover every accepted file type except CSV and TSV, which have unit
tests; scans turned to each side; corrupt, empty
and locked files; time limits; and a crash of the OCR process. Documents could not read files on the
worker or open web addresses.

In the Compose worker, 20 generated A4 pages at 300 DPI took 21 seconds with one thread, and all 900
lines were found. This is one run on the development Mac with clean, generated text: it shows
neither the speed on an x86 server nor the accuracy on real scans.

**Behaviour to know about:**

- **Nothing calls the engine yet.** Phase 4 connects it to the jobs.
- Spreadsheet results have one page per sheet, include hidden sheets and rows, and have no positions.
  Pictures and charts in spreadsheets are not read.
- The image was built and tested only for arm64. Phase 7 tested the x86 build, under emulation.

### Phase 4: worker and job lifecycle (done)

- Sending jobs to the workers, and the OCR task with claims, retries and graceful shutdown.
- Recovery of jobs whose worker died or whose queue message was lost.
- Automatic deletion of expired files, of uploads whose job was never stored because the API stopped
  in between, and of what killed workers left on disk.

**Verified:** 164 unit and integration tests and 40 OCR tests pass. On the running stack, documents
went from upload to result; 10 simultaneous submissions all completed; and a 40-page job finished
after its worker process was killed, after its whole container was killed, and after PostgreSQL was
restarted. A job submitted while Redis was down ran when Redis came back. Stopping the worker let its
job finish first. The logs held no file names, passwords, API keys or document text. A job that ends
every worker that takes it was tested without the stack: it fails after three attempts, and other
jobs continue.

**Behaviour to know about:**

- A dead worker's job starts again after up to about 2 minutes, from the beginning.
- Stopping a worker waits up to 2 minutes for its job. A longer job starts again, which counts as
  one of its 3 attempts.
- After a worker is killed, its working files can stay on its disk for up to about 2 hours.

### Phase 5: hardening and monitoring (done)

- Prometheus metrics: job counts by status, active jobs, OCR duration, queue wait, pages processed,
  processor and memory use.
- Processor and memory limits for containers.
- Security tests: hostile files, path traversal, oversized input, and log content checks.

- Fair turns: the next job comes from the client whose last job started longest ago.

**Verified:** 183 unit and integration tests and 53 OCR tests pass, the OCR tests under the worker's
memory limit. Small files that unpack to hundreds of megabytes, contain themselves, or never end did
not stop the worker, and the next document was read normally. On the running stack, 8 such files and
10 normal documents were submitted together: the 8 failed, the 10 completed, no container restarted,
and the worker's metrics matched the database. The logs held no file names or API keys. Choosing the
next job took 1.5 ms with 1,000 waiting and 100,000 finished jobs. The Python packages have no known
vulnerabilities, and the images none of high or critical severity that has a fix.

**Behaviour to know about:**

- **The worker's memory limit must fit in the machine's free memory.** The first choice, 7 GB, did not
  fit on the 8 GB development machine: test files used up the memory of the whole machine before they
  reached the limit. The default is now 4 GB, and Linux stops a document before anything else if the
  machine still runs out.
- With 4 GB, two files that each need 3 GB at the same time are contained, but they slow the worker
  down. In that test another client's six jobs took up to 64 seconds instead of 22. With 7 GB per
  worker, two such files fit.
- A file that crashes the OCR process is tried three times before its job fails.
- The OCR process can read the worker's environment, which holds the database and storage passwords.
  An attacker would need a flaw in LiteParse or LibreOffice that lets a document run code. The
  worker has no internet access, but this is not a complete barrier.
- The dependency scans are a snapshot of 12 December 2026. Repeat them, and rebuild the images with
  `--pull --no-cache` for new security updates, before each deployment.

### Phase 6: concurrency and performance (done)

- Tests for 10 simultaneous uploads, a full queue, worker failure, duplicates and large documents.
- Locust scenarios for request rate, average, P95 and P99 response time, queue wait, OCR time, pages
  per second, and processor and memory use.
- A comparison of worker and thread settings.

**Verified:** `PERFORMANCE.md` has the measurements and the hardware. On the complete service with two
worker containers and real OCR: 10 simultaneous documents from 5 clients each got their own result; 10
simultaneous duplicates ran once; a full queue refused new jobs and lost none; killing a worker lost
no job; and a 200-page scan did not hold up another client. 183 unit and integration tests, 56 OCR
tests and 6 stack tests pass.

**Found and fixed:** LiteParse keeps the decoded image of every page until it is done with a document.
Long scans could use up a worker's memory and fail after three attempts. Documents of more than 20
pages are now read in parts of 20, each by a new process.

**Behaviour to know about:**

- What LiteParse decides by comparing pages, such as heading levels, is decided for each 20 pages
  separately.
- Figures from the development Mac (arm64) do not predict x86 server speed. The time limit of 600
  seconds may be too short for 200 pages on a slower processor.

### Phase 7: documentation (done)

- `ARCHITECTURE.md`, `API_DOCUMENTATION.md`, `DEPLOYMENT.md`, `CONFIGURATION.md`, `PERFORMANCE.md`
  and `SECURITY.md`, plus a final `README.md`.
- A Python/FastAPI client example.

- A Compose file for HTTPS, which also lets the API run in several containers.
- Tests that compare the documentation with the code: settings, defaults, error codes and links.

**Verified:** the guide in `DEPLOYMENT.md` was followed in a fresh copy of the project, with `localhost` as
the domain: installation, HTTPS, two API and two worker containers, monitoring, backup, deletion of all data,
restore, a change of every secret, the build without the weights, and an update. The examples in
`README.md` and `API_DOCUMENTATION.md` were run against that copy. 203 unit and integration tests, 56 OCR
tests and 7 stack tests pass.

The x86 images were built on the development Mac and pass all 56 OCR tests there, under emulation. This
shows that they work, not how fast they are.

All images were scanned for known vulnerabilities. The API, worker and SeaweedFS images have none of high or
critical severity with a fix. Caddy, Redis and PostgreSQL have some: see
[SECURITY.md](SECURITY.md#keep-it-up-to-date).

**Not tested:** a certificate for a real domain, a real x86 server, and workers on several servers.

## 8. Project structure

```
app/
  api/           routes, authentication, uploads, shared connections, error responses
  core/          settings, logging, errors, security, rate limit, metrics
  middleware/    request IDs and access log
  db/            tables, sessions, job queries, job processing
  schemas/       request and response models
  storage/       S3 client
  ocr/           file type checks, conversion, tables, LiteParse engine, result files
  worker/        Celery application, job runner, queue, process limits, maintenance
  cli.py         operator commands: clients, API keys, storage
  main.py        API entry point
migrations/      database migrations
docker/          Dockerfile, Caddy configuration
examples/        Python client and a FastAPI application that uses it
tests/           unit, integration, ocr, concurrency, load
```

## 9. Not included

Unless you ask for them: webhooks, cancelling a job that is already running, languages other than
English as a supported option, Kubernetes manifests, and a web interface.

## 10. Before production

- [ ] Written confirmation from LlamaIndex that this is not a "Competing Service", or a commercial
      licence
- [x] All seven phases finished and their tests passing
- [ ] Benchmarks on the production hardware
- [ ] Results checked with real documents
- [ ] HTTPS, backups and alerts set up
- [ ] File retention agreed with the owners of the documents
