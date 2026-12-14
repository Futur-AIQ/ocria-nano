# Architecture

```
Client ──> API ──┬──> PostgreSQL   clients, keys and job state (source of truth)
                 ├──> SeaweedFS    uploads and results, over the S3 API
                 └──> Redis ─────> Workers ──> LibreOffice, LiteParse + OCRia-nano
                 Maintenance ────> lost jobs and expired files
```

| Part | Task | Runs as |
|---|---|---|
| API | Checks keys, limits and files; stores jobs; serves status and results | FastAPI, one process per container |
| Worker | Turns one document into four results | Celery, `OCR_WORKER_CONCURRENCY` processes per container |
| Maintenance | Returns lost jobs to the queue, deletes expired files, serves queue metrics | A small loop, one container |
| PostgreSQL | Clients, hashed API keys, jobs | |
| Redis | Wakes workers; counts requests for the rate limit | |
| SeaweedFS | Files | Any S3-compatible storage works |

Only the API can be reached from outside. The workers have no route to the internet.

## The life of a job

1. The API checks the API key, the limits, and that the file is what its name says. It stores the file,
   records the job as `QUEUED`, and sends a message through Redis.
2. A worker takes a job from PostgreSQL. Clients take turns: the next job is the oldest one of the client
   whose last job started longest ago.
3. The worker converts the file if necessary, counts its pages, and runs OCR once.
4. It stores the text, Markdown, JSON and layout results, and marks the job `COMPLETED`, or `FAILED` with
   an error code.

```
QUEUED ──> PROCESSING ──> COMPLETED
   │            ├───────> FAILED
   │            └───────> QUEUED      (temporary failure or dead worker, up to JOB_MAX_ATTEMPTS)
   └──> CANCELLED
```

### Why no job is lost or runs twice

- **Redis messages carry no job.** They only say that one is waiting; the worker then picks it in
  PostgreSQL. A lost message delays a job until the maintenance process notices it, and an extra one does
  nothing.
- **A claim is a row lock.** Two workers that look at the same time get different jobs.
- **A claim expires.** The worker renews it while it works. If the worker dies, the job returns to the
  queue after `JOB_LEASE_SECONDS`.
- **A worker that lost its job cannot change it.** Every update checks the attempt number, and each
  attempt writes its results to its own place.

### What happens when something fails

| Failure | Effect |
|---|---|
| A document is damaged, locked or too large | Its job fails at once with the reason |
| A document crashes the OCR process | Other jobs go on. The job is tried up to 3 times |
| A worker dies | Its jobs start again after about 2 minutes |
| Redis is down | Submissions are still accepted, and their jobs start when it returns. Rate limits are not applied meanwhile |
| SeaweedFS is down | Submissions and results answer 503. Jobs are tried again |
| PostgreSQL is down | Everything except `/health` answers 503 |

## Incoming requests and OCR are separate

The API only stores a document, so it accepts many at once. How many documents are *read* at once is fixed:
`worker containers x OCR_WORKER_CONCURRENCY`. The others wait in the queue. This keeps OCR processes from
competing for the same processor cores, which would make all of them slower.

Each Celery process has one job, and keeps one OCR process with the loaded model between jobs. The model is
therefore not loaded for every request.

## Reading a document

| File type | How it is read |
|---|---|
| PDF, JPG, PNG, TIFF, GIF, BMP, WebP | LiteParse. Text stored in a PDF is used as it is, and OCRia-nano reads the rest |
| DOC, DOCX, DOCM, PPT, PPTX, PPTM, ODT, ODP, RTF | LibreOffice converts it to PDF first |
| XLS, XLSX, XLSM, ODS, CSV, TSV | Directly as tables, without OCR. Printing a spreadsheet to PDF would cut off long values |

Some steps around LiteParse prevent silent errors that we found in version 2.23.3:

| LiteParse on its own | The service |
|---|---|
| Reads only the first page of a TIFF | Makes every picture in the file a page |
| Cuts a document at its page limit without a word | Counts the pages first and refuses the document |
| Leaves what looks like a page header out of the Markdown, including whole tables | Keeps it |
| Keeps all page images in memory until the document is done | Reads long documents 20 pages at a time |
| Can return an almost empty page for a sideways scan with a few lines | Adds a warning to the result |
| Lets an SVG file include other files of the worker | Refuses SVG |

LibreOffice and the OCR engine run in processes of their own, with limits for time and memory. One that
hangs is killed.

## Where data is kept

| Place | Contents | Kept |
|---|---|---|
| `jobs/{job_id}/input.{type}` in the bucket | The upload | `UPLOAD_RETENTION_HOURS` after the job |
| `jobs/{job_id}/` in the bucket, one folder per attempt | The four results | `RESULT_RETENTION_HOURS` after the job |
| PostgreSQL | Job records, clients, hashed keys | Until you delete them |
| Worker disk | Working files | Until the job ends |

## Technology choices

| Choice | Reason |
|---|---|
| SeaweedFS, not MinIO | MinIO's open-source edition is no longer maintained. The service uses only the S3 API, so the storage can be replaced |
| PostgreSQL decides which job runs, not Celery | Job state has one home, so a lost or repeated message cannot do harm |
| A maintenance process, not Celery beat | It also works while Redis is down or every worker is busy |
| LiteParse's separate OCR process | A crash or a time limit stays inside one process |

## Code

| Path | Contents |
|---|---|
| `app/api/` | Routes, authentication, uploads, error responses |
| `app/core/` | Settings, logging, security, rate limit, metrics |
| `app/middleware/` | Request IDs and the access log |
| `app/db/` | Tables, and the queries for the API (`jobs.py`) and the workers (`processing.py`) |
| `app/schemas/` | Request, response and result models |
| `app/storage/` | S3 client |
| `app/ocr/` | File checks, conversion, tables, LiteParse, result formats |
| `app/worker/` | Celery application, job runner, queue, process limits, maintenance |
| `app/cli.py` | Commands for clients and keys |
| `migrations/` | Database changes |
| `examples/` | A Python client, and a FastAPI application that uses it |

[plan.md](plan.md) has the history: what was tested in each phase, and what was found.
