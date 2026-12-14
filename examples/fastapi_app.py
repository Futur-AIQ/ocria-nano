"""A FastAPI application that uses the OCR service.

    export OCR_URL=http://localhost:8000 OCR_API_KEY=...
    uv run uvicorn examples.fastapi_app:app --port 8001

It hands documents on and returns at once, instead of keeping the browser waiting for OCR.
"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import Depends, FastAPI, HTTPException, Request, UploadFile

from examples.ocr_client import OcrClient, OcrError


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    async with OcrClient(os.environ["OCR_URL"], os.environ["OCR_API_KEY"]) as ocr:
        app.state.ocr = ocr
        yield


app = FastAPI(title="Example application", lifespan=lifespan)


def get_ocr(request: Request) -> OcrClient:
    return request.app.state.ocr


Ocr = Annotated[OcrClient, Depends(get_ocr)]


@app.post("/documents", status_code=202)
async def upload(file: UploadFile, ocr: Ocr) -> dict[str, str]:
    try:
        job_id = await ocr.submit(file.file, file.filename or "", output_format="markdown")
    except OcrError as error:
        raise HTTPException(422, str(error)) from None
    # A real application stores the job ID with the user who uploaded the document.
    return {"document_id": job_id}


@app.get("/documents/{document_id}")
async def read(document_id: str, ocr: Ocr) -> dict[str, Any]:
    # The OCR service knows your application, not its users. A real application checks here that the
    # document belongs to the user who asks for it.
    try:
        job = await ocr.job(document_id)
        if job["status"] != "COMPLETED":
            return {"status": job["status"], "error": job["error"]}
        return {
            "status": job["status"],
            "warnings": job["warnings"],
            "markdown": await ocr.result(document_id),
        }
    except OcrError as error:
        raise HTTPException(404, str(error)) from None
