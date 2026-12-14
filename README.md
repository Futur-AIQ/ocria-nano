# OCR service

A REST service that turns documents into text, Markdown, structured JSON or layout data. It is
built on [LiteParse](https://github.com/run-llama/liteparse) and
[OCRia-nano](https://huggingface.co/llamaindex/OCRia-nano), runs on CPU, and is designed to be
shared by any number of applications.

> **Not ready for production yet.** The service is complete and tested, but its licence question is open, and it
> has not been tried with real scans or at full speed on an x86 server. See
> [SECURITY.md](SECURITY.md#before-production).

> **Model licence:** the OCRia-nano weights are not open source. Their licence restricts commercial
> use and any service that competes with LlamaParse. Do not use them in production until LlamaIndex
> has confirmed in writing that your use is allowed. See [plan.md](plan.md#2-risks).

| Document | For |
|---|---|
| [API_DOCUMENTATION.md](API_DOCUMENTATION.md) | Developers of applications that use the service, with a Python client |
| [DEPLOYMENT.md](DEPLOYMENT.md) | Running it on a server: HTTPS, scaling, updates, backups, alerts |
| [CONFIGURATION.md](CONFIGURATION.md) | Every setting |
| [SECURITY.md](SECURITY.md) | What is protected, what is not, and what to do before production |
| [PERFORMANCE.md](PERFORMANCE.md) | Measured speed, and how to choose worker settings |
| [ARCHITECTURE.md](ARCHITECTURE.md) | How it works, and why |
| [plan.md](plan.md) | Decisions and the history of the project |

## How it works

1. An application submits a document with its API key and gets a job ID.
2. The job waits in a queue until a worker is free.
3. The application checks the job's status.
4. When the job is complete, the application downloads the result.

Clients take turns, so one client with many jobs does not hold up the others.

If a worker stops during a job, another one starts the job again. Uploaded files are deleted one day after
a job ends, and results after seven days.

```
Client ──> FastAPI ──┬──> PostgreSQL   job state
                     ├──> SeaweedFS    uploads and results
                     └──> Redis ─────> Celery workers ──> LiteParse + OCRia-nano
```

Accepted files: PDF, JPG, PNG, TIFF, GIF, BMP, WebP, DOC, DOCX, DOCM, XLS, XLSX, XLSM, PPT, PPTX, PPTM,
ODT, ODS, ODP, RTF, CSV and TSV, up to 50 MB and 200 pages. The content must match the extension.

Spreadsheets, CSV and TSV are read directly as tables, one page per sheet. Their results have no
positions, and pictures inside them are not read.

## Run

You need Docker with Compose, and at least 6 GB of memory that nothing else uses.

1. Create the configuration file:

   ```bash
   cp .env.example .env
   ```

2. Fill in the six empty secrets in `.env`. Generate a different value for each:

   ```bash
   openssl rand -hex 32
   ```

3. Start the service. The first build takes a few minutes and downloads the model
   weights, which means accepting their licence.

   ```bash
   docker compose up -d --build --wait
   ```

4. Check it:

   ```bash
   curl localhost:8000/health/ready
   ```

   ```json
   {"status":"ready","checks":{"postgres":"ok","redis":"ok","storage":"ok"}}
   ```

To stop it, run `docker compose down`. This takes about 30 seconds, because the storage server shuts
down slowly. Data is kept; add `-v` to **delete all stored data** as well.

## Use

Each application is a *client* with its own API keys, and sees only its own jobs.

1. Create a client and a key. The key is shown once, so store it.

   ```bash
   docker compose exec api python -m app.cli create-client my-app
   docker compose exec api python -m app.cli create-key my-app
   ```

2. Submit a document:

   ```bash
   curl localhost:8000/api/v1/ocr/jobs \
     -H "X-API-Key: $API_KEY" \
     -H "Idempotency-Key: invoice-42" \
     -F "file=@invoice.pdf" \
     -F "output_format=markdown"
   ```

   ```json
   {
     "job_id": "2b77e3aa-688a-4b84-9fa7-454552809042",
     "status": "QUEUED",
     "submitted_at": "2026-12-12T02:08:10.757449Z",
     "status_url": "/api/v1/ocr/jobs/2b77e3aa-688a-4b84-9fa7-454552809042"
   }
   ```

3. Check its status:

   ```bash
   curl -H "X-API-Key: $API_KEY" localhost:8000/api/v1/ocr/jobs/$JOB_ID
   ```

   The status is `QUEUED`, `PROCESSING`, `COMPLETED`, `FAILED` or `CANCELLED`. A failed job has an
   `error`. A completed one can have `warnings`, for example about a page on which no text was found.

4. Download the result when the job is `COMPLETED`:

   ```bash
   curl -H "X-API-Key: $API_KEY" localhost:8000/api/v1/ocr/jobs/$JOB_ID/result
   ```

   Every job has all four formats. Add `?format=text` (or `markdown`, `json`, `layout`) for another
   one than you asked for.

[API_DOCUMENTATION.md](API_DOCUMENTATION.md) has the other endpoints, the JSON format, the error codes and a
Python client.

## Configure

Settings come from `.env`; run `docker compose up -d --wait` after a change. The most important ones:

| Setting | Default | Purpose |
|---|---|---|
| `OCR_WORKER_CONCURRENCY` | `2` | Documents read at once. Raise `WORKER_CPUS` and `WORKER_MEMORY` with it |
| `WORKER_MEMORY`, `WORKER_CPUS` | `4g`, `2` | Must really be free on the machine |
| `API_BIND`, `API_PORT` | `127.0.0.1`, `8000` | Where the API listens; only this machine by default |
| `OCR_BACKEND` | `ocria-nano` | Or `tesseract`, which has no licence restriction but lower quality |

[CONFIGURATION.md](CONFIGURATION.md) has all of them.

## Monitor

The `api`, `worker` and `maintenance` containers each serve Prometheus metrics on port 9100, at
`/metrics`. The port is open only inside the `ocr-service_backend` network, so connect Prometheus to
that network. To take a look without Prometheus:

```bash
docker compose exec api python -c "import urllib.request as u; print(u.urlopen('http://worker:9100/metrics').read().decode())"
```

| Metric | Container | Meaning |
|---|---|---|
| `ocr_jobs{status}` | maintenance | Jobs `queued` and `processing` now |
| `ocr_oldest_waiting_job_seconds` | maintenance | How long the first waiting job has waited |
| `ocr_jobs_submitted_total{file_type}` | api | Accepted jobs |
| `ocr_jobs_finished_total{outcome}` | all | Jobs `completed`, `failed` or `cancelled` |
| `ocr_job_attempts_failed_total{reason}` | worker | Temporary failures, which are tried again |
| `ocr_jobs_recovered_total` | maintenance | Jobs queued again because their worker died |
| `ocr_job_queue_wait_seconds` | worker | Wait before each start, as a histogram |
| `ocr_job_duration_seconds` | worker | Processing time of completed jobs, as a histogram |
| `ocr_pages_processed_total` | worker | Pages of completed jobs |
| `ocr_http_request_duration_seconds{method,route,status}` | api | Requests, as a histogram |
| `ocr_container_memory_bytes`, `ocr_container_cpu_seconds_total` | all | Use by the whole container |

Add up `ocr_jobs_finished_total` over all containers: each one counts the jobs it ended. Counters start
at 0 again when a container restarts, which Prometheus's `rate()` and `increase()` allow for.

## Troubleshoot

- **The service does not start:** `docker compose ps -a` shows which container failed, and
  `docker compose logs <service>` shows why. `init` is expected to finish with `Exited (0)`.
- **`/health/ready` returns 503:** the response names the dependency that failed.
- **A job stays `QUEUED`:** check that `worker` and `maintenance` are running, and look at
  `docker compose logs worker`.
- **Jobs are slow, or fail with `PROCESSING_FAILED`:** the worker may be short of memory. Compare
  `ocr_container_memory_bytes` with `WORKER_MEMORY`. Increase it if the machine has memory to spare;
  otherwise lower `OCR_WORKER_CONCURRENCY`.
- **Port 8000 is in use:** set another `API_PORT` in `.env`.

Logs are JSON, one object per line. Every API response has an `X-Request-ID` header that matches the
`request_id` in the logs.

## Develop

You need [uv](https://docs.astral.sh/uv/), which installs Python 3.12 if it is missing. The
integration tests start their own PostgreSQL, Redis and SeaweedFS containers.

```bash
uv sync
uv run pytest                         # all tests
uv run pytest -m "not integration"    # without Docker
uv run ruff check .
uv run ruff format --check .
```

The stack tests start a complete, separate copy of the service with Docker Compose, use real OCR, and
delete it afterwards. They take about 6 minutes and need port 8010 and 5 GB of free memory:

```bash
STACK_TESTS=1 uv run pytest tests/concurrency
```

The benchmark does the same to measure speed, in about 45 minutes. Keep the machine idle meanwhile. It
prints its results and stores them in `tests/load/results/`; see [PERFORMANCE.md](PERFORMANCE.md).

```bash
uv run --group load python -m tests.load.benchmark
```

The OCR tests need LibreOffice and the model, so they run in their own image and are skipped elsewhere:

```bash
docker build -f docker/Dockerfile --target worker-test -t ocr-worker-test .
docker run --rm --network none ocr-worker-test
```

After changing the tables in `app/db/models.py`, create a migration with the next number and review
it before use. This needs a running PostgreSQL that has the earlier migrations, set through the
`POSTGRES_*` variables; the Compose database is not reachable from outside its network.

```bash
uv run alembic revision --autogenerate --rev-id 0005 -m "what changed"
```

| Path | Contents |
|---|---|
| `app/` | API, worker and shared code |
| `migrations/` | Database migrations |
| `docker/Dockerfile` | API and worker images; maintenance uses the API image |
| `docker-compose.yml` | The complete stack; `docker-compose.https.yml` adds HTTPS |
| `examples/` | A Python client, and a FastAPI application that uses it |
| `tests/` | Unit, integration, OCR and stack tests, and the benchmark |
