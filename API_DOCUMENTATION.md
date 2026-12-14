# API

Submit a document, wait for its job, and download the result:

```bash
export OCR_URL=http://localhost:8000 API_KEY=ocr_...

curl $OCR_URL/api/v1/ocr/jobs -H "X-API-Key: $API_KEY" -F "file=@invoice.pdf" -F "output_format=markdown"
curl $OCR_URL/api/v1/ocr/jobs/$JOB_ID -H "X-API-Key: $API_KEY"
curl $OCR_URL/api/v1/ocr/jobs/$JOB_ID/result -H "X-API-Key: $API_KEY"
```

For Python, [use the example client](#use-it-from-python). A running service also has interactive
documentation at `/docs`, and an OpenAPI description at `/openapi.json`.

| Endpoint | Purpose |
|---|---|
| [`POST /api/v1/ocr/jobs`](#submit-a-document) | Submit a document |
| [`GET /api/v1/ocr/jobs/{job_id}`](#check-a-job) | Job status |
| [`GET /api/v1/ocr/jobs/{job_id}/result`](#download-the-result) | Result |
| [`GET /api/v1/ocr/jobs`](#list-jobs) | List your jobs |
| [`DELETE /api/v1/ocr/jobs/{job_id}`](#cancel-a-job) | Cancel a waiting job |
| `GET /health`, `GET /health/ready` | The service runs; its dependencies respond. No key needed |

Every request except the health checks needs the header `X-API-Key`. The operator of the service
[creates keys](README.md#use). `/metrics` is
[not public](DEPLOYMENT.md#monitor).

## Submit a document

`POST /api/v1/ocr/jobs` with a `multipart/form-data` body:

| Field | Values |
|---|---|
| `file` | The document. Required. Its name must have the right extension |
| `output_format` | `json` (default), `markdown`, `text` or `layout`: the format you get by default. All four are always available |
| `language` | `en` (default, and the only value) |
| `password` | Opens a password-protected PDF |

The service accepts PDF, JPG, PNG, TIFF, GIF, BMP, WebP, DOC, DOCX, DOCM, XLS, XLSX, XLSM, PPT, PPTX, PPTM,
ODT, ODS, ODP, RTF, CSV and TSV, normally up to 50 MB and 200 pages. Password-protected Office files are not
supported.

```bash
curl $OCR_URL/api/v1/ocr/jobs \
  -H "X-API-Key: $API_KEY" \
  -H "Idempotency-Key: invoice-4711" \
  -F "file=@invoice.pdf" \
  -F "output_format=markdown"
```

```json
{
  "job_id": "c9134c71-234f-461b-89f8-769aa047a1e2",
  "status": "QUEUED",
  "submitted_at": "2026-12-13T01:25:51.234833Z",
  "status_url": "/api/v1/ocr/jobs/c9134c71-234f-461b-89f8-769aa047a1e2"
}
```

The answer comes as soon as the file is stored; OCR has not started yet.

**Send an `Idempotency-Key` header** (up to 255 visible ASCII characters), so that you can safely repeat a
request whose answer was lost. The same key with the same file, format and language returns the first job with
status 200. With a different one, the answer is 409. A key is remembered for as long as the job record, so
use a new one to process the same document again.

## Check a job

`GET /api/v1/ocr/jobs/{job_id}`

```json
{
  "job_id": "c9134c71-234f-461b-89f8-769aa047a1e2",
  "status": "COMPLETED",
  "submitted_at": "2026-12-13T01:25:51.234833Z",
  "status_url": "/api/v1/ocr/jobs/c9134c71-234f-461b-89f8-769aa047a1e2",
  "output_format": "markdown",
  "language": "en",
  "file": {"name": "invoice.pdf", "type": "pdf", "size_bytes": 2420, "page_count": 1},
  "started_at": "2026-12-13T01:25:51.240836Z",
  "completed_at": "2026-12-13T01:25:52.072780Z",
  "processing_seconds": 0.8289165420001154,
  "error": null,
  "warnings": [],
  "result_url": "/api/v1/ocr/jobs/c9134c71-234f-461b-89f8-769aa047a1e2/result"
}
```

Values that are not known yet are null. `page_count` is known once the job is completed.

| Status | Meaning |
|---|---|
| `QUEUED` | Waiting, for the first time or for another attempt |
| `PROCESSING` | A worker is reading the document |
| `COMPLETED` | The result is ready. Check `warnings` |
| `FAILED` | There is no result. `error` says why |
| `CANCELLED` | You cancelled it |

The last three are final. Ask again after 1 second at first, and less often for long jobs: status requests count
towards your limit of requests per minute. There are no webhooks.

A completed job can have **warnings** about single pages:

| Code | Meaning |
|---|---|
| `LITTLE_TEXT_FOUND` | The page is a picture on which almost no text was found. It may be blank, or sideways with only a few lines: turn it upright and submit it again |
| `PAGE_NOT_READ` | The page is damaged, and is missing from the result |

A failed job has one of these **error codes**. Only the last two are worth another try with the same document:

| Code | Meaning |
|---|---|
| `CORRUPT_DOCUMENT` | The file is damaged |
| `EMPTY_DOCUMENT` | It has no pages or no content |
| `PASSWORD_REQUIRED`, `PASSWORD_INCORRECT` | Submit it again with the right `password` |
| `TOO_MANY_PAGES`, `IMAGE_TOO_LARGE`, `TABLE_TOO_LARGE` | It is over a limit of the service |
| `CONVERSION_TIMEOUT`, `PROCESSING_TIMEOUT` | It took too long. Try it in smaller parts |
| `PROCESSING_FAILED` | The service failed, after several attempts |

## Download the result

`GET /api/v1/ocr/jobs/{job_id}/result`, with `?format=` for another format than you asked for.

| Answer | Meaning |
|---|---|
| 200 | The result |
| 202 | Not ready yet. The body is the job, as above, **not a result** |
| 409 | The job failed or was cancelled |
| 410 | The result has been deleted, normally 7 days after the job |

| Format | Contents |
|---|---|
| `text` | Plain text. A form feed character separates pages |
| `markdown` | Headings, lists and tables. A line of five hyphens separates pages. Spreadsheets have one table per sheet, without it |
| `json` | Everything: text, blocks, tables and positions for each page |
| `layout` | Like `json`, with the text only in `text_items` |

Escape results before you show them in a web page. They contain whatever the document's author wrote.

### The JSON format

```json
{
  "schema_version": "1.0",
  "engine": {"liteparse_version": "2.23.3", "ocr_backend": "ocria-nano", "model_version": "1.5.0"},
  "document": {
    "file_type": "pdf",
    "page_count": 1,
    "metadata": {"creator": null, "producer": null, "created": "D:20261213012551Z", "modified": "D:20261213012551Z"}
  },
  "warnings": [],
  "pages": [
    {
      "page_number": 1,
      "label": null,
      "width": 595.2000122070312,
      "height": 841.9199829101562,
      "used_ocr": true,
      "text": "Invoice 4711\n\nTotal amount: 250.00 EUR",
      "blocks": [
        {
          "type": "heading",
          "box": {"x": 71.49, "y": 88.65, "width": 179.12, "height": 34.2},
          "level": 1,
          "text": "Invoice 4711",
          "header": null,
          "rows": null
        },
        {
          "type": "paragraph",
          "box": {"x": 72.29, "y": 152.58, "width": 191.35, "height": 21.05},
          "level": null,
          "text": "Total amount: 250.00 EUR",
          "header": null,
          "rows": null
        }
      ],
      "text_items": [
        {
          "text": "Invoice 4711",
          "box": {"x": 71.49, "y": 88.65, "width": 179.12, "height": 34.2},
          "rotation": 0.0,
          "confidence": 0.9860000014305115
        },
        {
          "text": "Total amount: 250.00 EUR",
          "box": {"x": 72.29, "y": 152.58, "width": 191.35, "height": 21.05},
          "rotation": 0.0,
          "confidence": 0.9900000095367432
        }
      ]
    }
  ]
}
```

| Field | Meaning |
|---|---|
| `schema_version` | Changes when the format does |
| `engine` | Null for spreadsheets, CSV and TSV, which need no OCR |
| `document.metadata` | From the PDF file. Null for other types |
| `pages[].label` | The page number printed in a PDF, such as `iv`, or the name of a spreadsheet's sheet |
| `pages[].width`, `height` | In points (1/72 inch). Null for spreadsheets, CSV and TSV |
| `pages[].used_ocr` | Whether OCR read any text on the page. False if all of it was stored in the document |
| `pages[].blocks` | Parts of the page in reading order |
| `pages[].text_items` | Each piece of text with its position |
| `text_items[].confidence` | 0 to 1 for text read by OCR. Null for text stored in the document |
| `box` | `x` and `y` are the distance of the upper left corner from that of the page, in points |

Block types are `heading`, `paragraph`, `list_item`, `code`, `table`, `merged_table`, `grid_fallback`,
`page_header`, `page_footer`, `rule` and `figure`.

- Tables have `rows`, and `header` if there is a separate one. Cells have `text` and `box`.
- A `merged_table` has cells that span rows or columns. Each appears once, where it starts. The spans are only
  in the Markdown.
- A `grid_fallback` is text in columns that could not be read as a table.
- Text inside pictures and diagrams is only in `text` and `text_items`, not in `blocks`.
- A value that is not known is null, never a guess.

## List jobs

`GET /api/v1/ocr/jobs` returns your jobs, newest first.

| Parameter | Values |
|---|---|
| `status` | Only jobs with this status |
| `limit` | 1 to 100 (default 20) |
| `cursor` | `next_cursor` of the previous page |

```bash
curl "$OCR_URL/api/v1/ocr/jobs?status=COMPLETED&limit=50" -H "X-API-Key: $API_KEY"
```

```json
{"items": [{"job_id": "...", "status": "COMPLETED", "...": "..."}], "next_cursor": null}
```

`items` has the same fields as a single job. `next_cursor` is null on the last page.

## Cancel a job

`DELETE /api/v1/ocr/jobs/{job_id}` cancels a job that has not started, and deletes its file. It returns the job. A
job that has started cannot be cancelled: the answer is 409.

## Errors

Every error has the same form. `details` is there only for some codes.

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "The request is not valid.",
    "request_id": "f6bc1491a75d477d8722a060b7126d6f",
    "details": {"fields": [{"field": "language", "message": "Value error, Supported languages: en"}]}
  }
}
```

Use `code` in programs. `message` is for people and can change. Give the `request_id` to the operator of the
service when you report a problem; it is also in the `X-Request-ID` header of every answer.

| Status | Code | What to do |
|---|---|---|
| 400 | `CLIENT_DISCONNECTED`, `BAD_REQUEST` | The upload was interrupted, or its form is not valid |
| 401 | `UNAUTHORIZED` | Check the API key |
| 404 | `JOB_NOT_FOUND` | Wrong ID, or another client's job |
| 409 | `IDEMPOTENCY_KEY_REUSED` | Use a new key for a different document |
| 409 | `JOB_FAILED` | `details.job_error_code` has the job's error code |
| 409 | `JOB_CANCELLED`, `JOB_NOT_CANCELLABLE` | |
| 410 | `RESULT_EXPIRED` | Submit the document again |
| 413 | `FILE_TOO_LARGE` | `details.max_bytes` has the limit |
| 415 | `UNSUPPORTED_FILE_TYPE` | `details.supported_extensions` has the list |
| 415 | `CONTENT_TYPE_MISMATCH`, `FILE_CONTENT_MISMATCH` | The file is not what its name or declared type says |
| 422 | `VALIDATION_ERROR` | `details.fields` names the fields |
| 422 | `EMPTY_FILE`, `INVALID_CURSOR` | |
| 422 | `PASSWORD_PROTECTED` | Remove the password from the Office file |
| 429 | `RATE_LIMIT_EXCEEDED`, `TOO_MANY_QUEUED_JOBS` | Wait as long as `Retry-After` says |
| 500 | `INTERNAL_ERROR` | Report it |
| 503 | `SERVICE_UNAVAILABLE`, `QUEUE_FULL` | Wait as long as `Retry-After` says |

`Retry-After` is in seconds. Repeat other errors only after you have changed something.

## Use it from Python

[examples/ocr_client.py](examples/ocr_client.py) is a small asynchronous client. Copy it into your application; it
needs only `httpx`. It repeats requests when the service is busy, without creating a job twice.

```python
import asyncio
import os

from ocr_client import OcrClient


async def main() -> None:
    async with OcrClient(os.environ["OCR_URL"], os.environ["API_KEY"]) as ocr:
        with open("invoice.pdf", "rb") as file:
            job_id = await ocr.submit(file, "invoice.pdf", output_format="markdown")
        job = await ocr.wait(job_id)
        print(job["warnings"])
        print(await ocr.result(job_id))


asyncio.run(main())
```

[examples/fastapi_app.py](examples/fastapi_app.py) is a FastAPI application that uses this client. In a web
application:

- **Do not wait for OCR inside a request.** Return the job's ID and let the browser ask again, as the example does.
- **Check who may see a document.** The OCR service knows your application, but not its users.
- **Create one client for the whole application,** and close it at the end.

Try it in this project:

```bash
export OCR_URL=http://localhost:8000 OCR_API_KEY=ocr_...
uv run uvicorn examples.fastapi_app:app --port 8001
```

```bash
curl localhost:8001/documents -F "file=@invoice.pdf"
curl localhost:8001/documents/$DOCUMENT_ID
```
