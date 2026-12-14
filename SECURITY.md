# Security

What the service protects against, what it does not, and what you have to do yourself.

## Before production

- [ ] **Licence.** Get written confirmation from LlamaIndex that your use of the OCRia-nano weights is
      allowed. Without a commercial licence they exclude organisations with more than $2M in revenue or
      funding, and any service that competes with LlamaParse, which may include an OCR API. The
      alternative is [Tesseract](DEPLOYMENT.md#without-the-ocria-nano-weights).
- [ ] **HTTPS.** Without it, API keys and documents cross the network unencrypted.
      [Set it up](DEPLOYMENT.md#install).
- [ ] **Real documents.** Accuracy was only tested with clean, generated text. Try your own documents.
- [ ] **Retention.** Agree with the owners of the documents how long they are kept.
- [ ] **Backups and alerts.** [Set them up](DEPLOYMENT.md#back-up-and-restore), and try a restore.
- [ ] **Images.** [Look for newer PostgreSQL and Redis images](#keep-it-up-to-date) with security updates.
- [ ] **Interactive documentation.** Set `DOCS_ENABLED=false` if outsiders can reach the API.

## Clients and API keys

- Each application is a client, and sees only its own jobs. Another client's job answers 404, like one
  that does not exist.
- **The service does not know the users of your application.** Your application must check who may see
  which job.
- Keys are 256 random bits. The database has only a keyed hash, so a copy of it cannot be used to sign in.
  A key is shown once, when you create it.
- A wrong, expired or revoked key always gets the same answer.
- Keys can expire: `create-key my-app --expires-in-days 90`.
- Keep keys on servers. Never put one in a web page or a mobile app.

If a key leaks, find its prefix and revoke it. This works at once:

```bash
docker compose exec api python -m app.cli list-keys
docker compose exec api python -m app.cli revoke-key PREFIX
```

Each client has a limit for requests and for waiting jobs. Requests without a valid key are refused before
their file is read, but they are not counted or limited. If the API is open to the internet, limit them in
your proxy or firewall.

## Uploaded files

Every document is treated as hostile.

| Threat | Protection |
|---|---|
| A file that is not what its name says | Extension, declared type and content must agree |
| Paths or scripts in file names | The name is only shown, never used as a path |
| Very large files | The upload stops at the limit |
| Small files that unpack to gigabytes, or never end | Limits for memory, time, pages, pixels and table cells |
| Office macros, and links to other files or websites | Macros are off, links are not loaded, and workers have no internet access |
| A document that crashes the reader | It runs in its own process, as a user without rights, on a read-only file system |
| Results with HTML or scripts | Sent so that browsers do not run them. **Your application must still escape them** |

**Results are untrusted text.** They contain whatever the document's author wrote. Take care when you put them
into a web page, a spreadsheet, or a prompt for a language model.

## Data and retention

| Data | Kept |
|---|---|
| Uploaded files | 1 day after the job (`UPLOAD_RETENTION_HOURS`); deleted at once when a job is cancelled |
| Results | 7 days after the job (`RESULT_RETENTION_HOURS`) |
| PDF passwords | Encrypted, until the job ends |
| Job records: file name, size, hash, times, errors | **Until you delete them.** There is no automatic deletion |
| Logs | Job and client IDs, file types and sizes. No file names, document text, passwords or keys |

- A client cannot delete a finished job's files before their time.
- Files and the database are not encrypted on disk. Encrypt the server's disk if you need this.
- Backups contain documents that the service has deleted since.

## Network and containers

- Only the API, or Caddy, has a port outside. PostgreSQL, Redis, storage, workers and metrics are on a
  private network.
- The service's own containers run without root rights or extra capabilities, with a read-only file system
  and limits for memory, processor and processes.
- The PostgreSQL, Redis, SeaweedFS and Caddy images are pinned by digest, and Python packages by a lock file.
  System packages in the API, worker and Caddy images, such as LibreOffice, get security updates at each build.

## Known weaknesses

- **The OCR process can read the worker's environment,** which has the passwords for the database, Redis and
  storage. An attacker would need a flaw in LiteParse or LibreOffice that lets a document run code. They
  could then reach the documents of every client. The worker has no internet access, but this is not a
  complete barrier.
- Traffic inside the private network is not encrypted. This matters if you spread the service over several
  servers.
- All clients share the OCR workers. They take turns, but hostile documents from one can slow down the
  others.
- The service has had no independent security review.

## Keep it up to date

Images were last scanned with Trivy, and Python packages with pip-audit, on 13 December 2026. These are the
known vulnerabilities of high or critical severity for which a fix exists:

| Scanned | Found | Notes |
|---|---|---|
| API and worker images | None | |
| Python packages | None of any severity | |
| SeaweedFS image | None | |
| Caddy image | 2 high | In libraries inside Caddy itself, for reading Zstandard data and HTML. Both can only stop or slow down the program. The supplied configuration is not meant to use either. Needs a new Caddy release |
| Redis image | 1 high | In the Zstandard library of Debian |
| PostgreSQL image | 38 findings, 1 of them critical | In Debian packages such as OpenSSL, and in `gosu`, which only starts the database. The critical one is in `gosu`. The pinned image was the newest for this version |

PostgreSQL and Redis can only be reached from the private network, which lowers the risk but does not remove it.
Check for newer images before you go to production.

This changes over time. About once a month, [rebuild the images](DEPLOYMENT.md#update). That updates the API,
worker and Caddy images. PostgreSQL, Redis and SeaweedFS stay as they are until you change their version and
digest in `docker-compose.yml`.
