# Deployment

How to run the service on one Linux server with Docker Compose. To try it on your own computer, the
[README](README.md#run) is enough.

> Before production: the OCRia-nano weights have a licence that may not allow your use. See
> [SECURITY.md](SECURITY.md#before-production) for this and the other open points.

## Requirements

- Linux on x86-64 or arm64, with Docker Engine and Compose 2.24 or newer.
- At least 6 GB of memory that nothing else uses, and 2 processor cores for OCR.
- Disk space for the images (about 2.5 GB), and for one day of uploads and seven days of results.
- Internet access while the images are built. Running needs none, apart from HTTPS certificates.
- For HTTPS: a domain name that points to the server, with ports 80 and 443 open.

[PERFORMANCE.md](PERFORMANCE.md) helps to choose the number of cores. Run its benchmark on the server,
because the published numbers come from a different processor.

## Install

1. Copy the project to the server, and create the configuration with six random secrets:

   ```bash
   cp .env.example .env
   chmod 600 .env
   for name in POSTGRES_PASSWORD REDIS_PASSWORD S3_ACCESS_KEY S3_SECRET_KEY API_KEY_PEPPER DOCUMENT_PASSWORD_KEY; do
     sed -i.bak "s/^$name=$/$name=$(openssl rand -hex 32)/" .env
   done
   rm .env.bak
   ```

2. For HTTPS, add two lines to `.env`, with your own domain. Caddy then gets a certificate by itself,
   and the API no longer has a port of its own:

   ```
   COMPOSE_FILE=docker-compose.yml:docker-compose.https.yml
   OCR_DOMAIN=ocr.example.com
   ```

   Without these lines the API listens on `127.0.0.1:8000`, for a reverse proxy that you already have.
   That proxy must accept uploads of 51 MB.

3. Turn off the interactive documentation if outsiders can reach the API: `DOCS_ENABLED=false`.

4. Build and start. The build downloads the model weights, which means accepting their licence. To
   leave them out, see [Without the OCRia-nano weights](#without-the-ocria-nano-weights).

   ```bash
   docker compose build
   docker compose up -d --wait
   ```

5. Check it, and create the first client and key:

   ```bash
   curl https://ocr.example.com/health/ready
   docker compose exec api python -m app.cli create-client my-app
   docker compose exec api python -m app.cli create-key my-app
   ```

6. **Copy `.env` to a safe place.** A backup of the data cannot be used without its secrets.

The containers start again by themselves after a crash or a restart of the server.

## Start and stop

| Command | Effect |
|---|---|
| `docker compose up -d --wait` | Start, or apply changes to `.env` |
| `docker compose down` | Stop. Data is kept. Takes up to 2 minutes, because running jobs are finished first |
| `docker compose down -v` | Stop and **delete all data** |
| `docker compose ps` | State of the containers |
| `docker compose logs -f api worker` | Follow the logs |

A job that is not finished after 2 minutes is stopped and starts again later.

## Scale

**OCR** is nearly always the limit. Either raise `OCR_WORKER_CONCURRENCY` together with `WORKER_CPUS` and
`WORKER_MEMORY` in `.env`, or run more worker containers:

```bash
docker compose up -d --wait --scale worker=2
```

**The API** is one process for each container. With `docker-compose.https.yml`, Caddy spreads requests
over all of them:

```bash
docker compose up -d --wait --scale api=2 --scale worker=2
```

Use the same `--scale` options with every later `up`, or the extra containers are removed. Each worker
container needs its own `WORKER_MEMORY`.

Each API container opens up to `DB_POOL_SIZE + DB_MAX_OVERFLOW` (20) database connections, and each job
that runs opens a few more. PostgreSQL allows 100.

To run workers on other servers, they need to reach PostgreSQL, Redis and the object storage. The Compose
file keeps these on a private network, so that is a different setup, which has not been tested.

## Update

1. [Back up](#back-up-and-restore) the data. Database changes cannot be undone without a backup.
2. Replace the project files, and keep `.env`. Compare it with the new `.env.example`.
3. Build with the latest security updates, and restart:

   ```bash
   docker compose build --pull --no-cache
   docker compose up -d --wait
   ```

The start applies database changes first. Expect a short interruption. Repeat step 3 about once a month
even without a new version: the images contain LibreOffice and other software that receives security
updates. PostgreSQL, Redis and SeaweedFS are [not updated by this](SECURITY.md#keep-it-up-to-date).

A new LiteParse version can change results, so it is pinned exactly. Run the OCR tests and compare the
results of your own documents before you change it.

## Back up and restore

The data is in two volumes: the database, and the uploaded files and results. Back up both at the same
time, because each is useless without the other. Backups contain your clients' documents, including some
that the service has deleted since.

```bash
umask 077  # so that other users of the server cannot read the backup
docker compose stop api worker maintenance
docker compose exec -T postgres sh -c 'pg_dump -U "$POSTGRES_USER" -Fc "$POSTGRES_DB"' > ocr-database.dump
docker compose stop seaweedfs
docker run --rm --user root -v ocr-service_seaweedfs-data:/data:ro ocr-service-api tar -C /data -cf - . > ocr-files.tar
docker compose up -d --wait
```

The service is unavailable meanwhile. Redis needs no backup: the waiting jobs are in the database.

To restore on a new server, or after `down -v`, put the project and the **old** `.env` in place, and then:

```bash
docker compose build
docker compose create seaweedfs
docker run --rm -i --user root -v ocr-service_seaweedfs-data:/data ocr-service-api tar -C /data -xf - < ocr-files.tar
docker compose up -d --wait postgres
docker compose exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists' < ocr-database.dump
docker compose up -d --wait
```

## Change a secret

Change the value in `.env` and run `docker compose up -d --wait`. Some need more:

| Secret | What else to do |
|---|---|
| A client's API key | Not in `.env`: run `create-key`, switch the application over, then `revoke-key` |
| `POSTGRES_PASSWORD` | First change it in the database, with the command below |
| `REDIS_PASSWORD`, `S3_ACCESS_KEY`, `S3_SECRET_KEY` | Nothing |
| `API_KEY_PEPPER` | Every API key stops working. Create new ones |
| `DOCUMENT_PASSWORD_KEY` | Wait until no job is queued or running. Waiting password-protected PDFs would fail |

```bash
docker compose exec postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\password"'
```

## Monitor

The README lists the [metrics](README.md#monitor). To collect them, run Prometheus in the service's private
network with this `prometheus.yml`, which also finds scaled containers:

```yaml
global:
  scrape_interval: 15s
scrape_configs:
  - job_name: ocr
    dns_sd_configs:
      - names: [api, worker, maintenance]
        type: A
        port: 9100
```

```bash
docker run -d --name ocr-prometheus --network ocr-service_backend \
  -v "$PWD/prometheus.yml:/etc/prometheus/prometheus.yml:ro" prom/prometheus:v3.17.0
```

That network has no way out, so to open Prometheus or to send alerts, connect it to a second network of
your own.

| Question | Query |
|---|---|
| Pages per second | `sum(rate(ocr_pages_processed_total[5m]))` |
| Average processing time | `sum(rate(ocr_job_duration_seconds_sum[5m])) / sum(rate(ocr_job_duration_seconds_count[5m]))` |
| 95% of jobs start within | `histogram_quantile(0.95, sum by (le) (rate(ocr_job_queue_wait_seconds_bucket[5m])))` |
| Finished jobs by outcome | `sum by (outcome) (increase(ocr_jobs_finished_total[1h]))` |
| Processor cores used by the API, workers and maintenance | `sum(rate(ocr_container_cpu_seconds_total[5m]))` |

Useful alerts. Choose the limits that fit your use:

| Alert | Condition |
|---|---|
| Jobs wait too long, or no worker runs | `ocr_oldest_waiting_job_seconds > 900` |
| Part of the service is down | `count(up{job="ocr"} == 1) < 3 or absent(up{job="ocr"} == 1)`, with your number of containers |
| The API has errors | `sum(rate(ocr_http_request_duration_seconds_count{status=~"5.."}[5m])) > 0.1` |
| Workers die | `increase(ocr_jobs_recovered_total[1h]) > 0` |

Also watch the free disk space of the server, and `https://ocr.example.com/health/ready` from outside.

Logs are JSON on standard output. Docker keeps 50 MB for each container; send them elsewhere to keep them
longer.

## Without the OCRia-nano weights

Tesseract has no licence restrictions, but reads less well. Set this in `.env`:

```
OCR_BACKEND=tesseract
```

and build without the weights:

```bash
docker compose build --build-arg OCR_MODEL=none
docker compose up -d --wait
```

Use the same `--build-arg` with every later build.
