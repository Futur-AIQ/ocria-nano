# Configuration

All settings are environment variables in `.env`. [.env.example](.env.example) has every one with its
default. After a change, run `docker compose up -d --wait`: it restarts only what the change affects.

## Required secrets

They have no defaults, and the service does not start without them. Use a different random value for each:
`openssl rand -hex 32`. [DEPLOYMENT.md](DEPLOYMENT.md#change-a-secret) explains how to change them later.

| Setting | Purpose |
|---|---|
| `POSTGRES_PASSWORD` | Database password |
| `REDIS_PASSWORD` | Queue password |
| `S3_ACCESS_KEY`, `S3_SECRET_KEY` | Object storage credentials |
| `API_KEY_PEPPER` | Needed to check API keys, so a stolen database is not enough. At least 32 characters |
| `DOCUMENT_PASSWORD_KEY` | Encrypts PDF passwords while a job waits. At least 32 characters |

## API

| Setting | Default | Purpose |
|---|---|---|
| `API_BIND` | `127.0.0.1` | Address the API listens on. Only this machine by default |
| `API_PORT` | `8000` | Port the API listens on |
| `LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR`, for every part of the service |
| `DOCS_ENABLED` | `true` | Serve the interactive documentation at `/docs` |
| `CORS_ALLOWED_ORIGINS` | `[]` | JSON list of websites whose pages may call the API, such as `["https://app.example.com"]`. Leave it empty: an API key in a web page can be read by every visitor |
| `READINESS_TIMEOUT_SECONDS` | `3` | Time `/health/ready` gives each dependency |
| `DB_POOL_SIZE` | `10` | Database connections each process keeps open |
| `DB_MAX_OVERFLOW` | `10` | Further connections it may open when busy |

With [docker-compose.https.yml](docker-compose.https.yml), `OCR_DOMAIN` is the domain name, and `API_BIND`
and `API_PORT` have no effect.

## Limits for clients

| Setting | Default | Purpose |
|---|---|---|
| `MAX_UPLOAD_BYTES` | `52428800` | Largest file (50 MB). The API container's disk must have room for all uploads that arrive at once |
| `REQUESTS_PER_MINUTE` | `60` | Requests from one client, including status requests |
| `MAX_QUEUED_JOBS_PER_CLIENT` | `100` | Waiting jobs of one client |
| `MAX_QUEUED_JOBS_TOTAL` | `1000` | Waiting jobs of all clients together |

`create-client` can set the second and third for one client: `--requests-per-minute` and
`--max-queued-jobs`.

## OCR

[PERFORMANCE.md](PERFORMANCE.md#worker-settings) compares the first three.

| Setting | Default | Purpose |
|---|---|---|
| `OCR_WORKER_CONCURRENCY` | `2` | Jobs each worker container runs at once |
| `OCR_PARALLEL_PAGES` | `1` | Pages of one document read at once. Higher values finish long documents sooner |
| `OCR_THREADS` | `1` | Threads for each page. Higher values are inefficient |
| `OCR_BACKEND` | `ocria-nano` | Or `tesseract`, which has no licence restriction but lower quality |
| `MAX_PAGES` | `200` | Longest document |
| `MAX_IMAGE_PIXELS` | `100000000` | Largest image. An A3 page at 600 DPI has 70 million pixels |
| `MAX_TABLE_CELLS` | `500000` | Largest spreadsheet, CSV or TSV file |
| `CONVERSION_TIMEOUT_SECONDS` | `120` | Time to convert an Office document |
| `OCR_TIMEOUT_SECONDS` | `600` | Time to read a document. Long scans on a slow processor may need more |

## Jobs

| Setting | Default | Purpose |
|---|---|---|
| `JOB_MAX_ATTEMPTS` | `3` | How often a job may start. Only temporary failures and dead workers lead to another attempt |
| `JOB_RETRY_DELAY_SECONDS` | `30` | Wait before the second attempt. Each further wait is longer by the same amount |
| `JOB_LEASE_SECONDS` | `120` | How long a dead worker's job waits before another worker gets it |
| `RECOVERY_INTERVAL_SECONDS` | `15` | How often the service looks for such jobs |

## File retention

Counted from the end of the job. Job records, with their file names, are kept; see
[SECURITY.md](SECURITY.md#data-and-retention).

| Setting | Default | Purpose |
|---|---|---|
| `UPLOAD_RETENTION_HOURS` | `24` | When uploaded files are deleted |
| `RESULT_RETENTION_HOURS` | `168` | When results are deleted (7 days) |
| `CLEANUP_INTERVAL_SECONDS` | `3600` | How often files are deleted |

## Memory and processor limits

| Setting | Default | Purpose |
|---|---|---|
| `WORKER_MEMORY` | `4g` | For each worker container. Must really be free on the machine |
| `WORKER_CPUS` | `2` | Use at least jobs x pages x threads |
| `PROCESS_MEMORY_BYTES` | `3221225472` | For each process that opens a document (3 GB). Less can make very large pages fail |
| `API_MEMORY`, `API_CPUS` | `512m`, `1` | The API is one process, so more than 1 core does not help |
| `POSTGRES_MEMORY`, `POSTGRES_CPUS` | `1g`, `1` | |
| `REDIS_MEMORY`, `REDIS_CPUS` | `512m`, `1` | |
| `STORAGE_MEMORY`, `STORAGE_CPUS` | `1g`, `1` | |

4 GB of worker memory is enough for two normal documents at once. With many very large or hostile files,
`OCR_WORKER_CONCURRENCY` x 3 GB plus 1 GB avoids slow periods and repeated attempts.

## Names

Choose these before the first start. Changing them later does not rename or move existing data.

| Setting | Default |
|---|---|
| `POSTGRES_DB`, `POSTGRES_USER` | `ocr`, `ocr` |
| `S3_BUCKET` | `ocr-documents` |
| `S3_REGION` | `us-east-1` |
