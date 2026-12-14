import uuid
from datetime import datetime

from pydantic import BaseModel, Field

from app.db.models import JobStatus, OcrJob, OutputFormat


def status_url(job_id: uuid.UUID) -> str:
    return f"/api/v1/ocr/jobs/{job_id}"


class JobAccepted(BaseModel):
    job_id: uuid.UUID
    status: JobStatus
    submitted_at: datetime
    status_url: str = Field(description="Path on this service where the job's status is available.")

    @classmethod
    def from_job(cls, job: OcrJob) -> "JobAccepted":
        return cls(
            job_id=job.id,
            status=JobStatus(job.status),
            submitted_at=job.created_at,
            status_url=status_url(job.id),
        )


class JobFile(BaseModel):
    name: str
    type: str
    size_bytes: int
    page_count: int | None = Field(description="Known once the job is completed.")


class JobError(BaseModel):
    code: str
    message: str | None


class JobWarning(BaseModel):
    code: str
    page_number: int
    message: str


class JobDetails(JobAccepted):
    output_format: OutputFormat
    language: str
    file: JobFile
    started_at: datetime | None
    completed_at: datetime | None
    processing_seconds: float | None
    error: JobError | None
    warnings: list[JobWarning] = Field(
        description="Problems with a completed result, such as a page on which no text was found."
    )
    result_url: str | None = Field(description="Set when a result can be downloaded.")

    @classmethod
    def from_job(cls, job: OcrJob) -> "JobDetails":
        has_result = job.status == JobStatus.COMPLETED and job.files_deleted_at is None
        return cls(
            **JobAccepted.from_job(job).model_dump(),
            output_format=OutputFormat(job.output_format),
            language=job.language,
            file=JobFile(
                name=job.original_filename,
                type=job.file_type,
                size_bytes=job.file_size,
                page_count=job.page_count,
            ),
            started_at=job.started_at,
            completed_at=job.completed_at,
            processing_seconds=job.processing_duration,
            error=JobError(code=job.error_code, message=job.error_message)
            if job.error_code
            else None,
            warnings=[JobWarning(**warning) for warning in job.warnings or []],
            result_url=f"{status_url(job.id)}/result" if has_result else None,
        )


class JobList(BaseModel):
    items: list[JobDetails]
    next_cursor: str | None = Field(
        description="Pass as `cursor` to get the next page. Null on the last page."
    )
