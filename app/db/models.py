"""Database tables. PostgreSQL is the source of truth for job state."""

import uuid
from datetime import datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    MetaData,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class JobStatus(StrEnum):
    QUEUED = "QUEUED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class OutputFormat(StrEnum):
    TEXT = "text"
    MARKDOWN = "markdown"
    JSON = "json"
    LAYOUT = "layout"


def _one_of(column: str, values: type[StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(v.value) for v in values)})"


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {datetime: DateTime(timezone=True)}  # noqa: RUF012


class ApiClient(Base):
    """An application that uses the service. It owns its keys and its jobs."""

    __tablename__ = "api_clients"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    is_active: Mapped[bool] = mapped_column(default=True, server_default="true")
    # NULL uses the service-wide default.
    requests_per_minute: Mapped[int | None]
    max_queued_jobs: Mapped[int | None]
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())


class ApiKey(Base):
    """Only a keyed hash is stored; the key itself is shown once, when it is created."""

    __tablename__ = "api_keys"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("api_clients.id", ondelete="CASCADE"), index=True
    )
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    expires_at: Mapped[datetime | None]
    revoked_at: Mapped[datetime | None]


class OcrJob(Base):
    __tablename__ = "ocr_jobs"
    __table_args__ = (
        CheckConstraint(_one_of("status", JobStatus), name="status"),
        CheckConstraint(_one_of("output_format", OutputFormat), name="output_format"),
        UniqueConstraint("client_id", "idempotency_key"),
        Index("ix_ocr_jobs_client_id_created_at", "client_id", "created_at"),
        Index("ix_ocr_jobs_client_id_started_at", "client_id", "started_at"),
        Index("ix_ocr_jobs_status_created_at", "status", "created_at"),
        Index(
            "ix_ocr_jobs_completed_at",
            "completed_at",
            postgresql_where=text("files_deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    client_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("api_clients.id", ondelete="RESTRICT"))
    idempotency_key: Mapped[str | None] = mapped_column(String(255))

    original_filename: Mapped[str] = mapped_column(String(255))
    file_type: Mapped[str] = mapped_column(String(16))
    file_size: Mapped[int] = mapped_column(BigInteger)
    content_sha256: Mapped[str] = mapped_column(String(64))
    output_format: Mapped[str] = mapped_column(String(16))
    language: Mapped[str] = mapped_column(String(16), default="en", server_default="en")

    status: Mapped[str] = mapped_column(
        String(16), default=JobStatus.QUEUED, server_default=JobStatus.QUEUED.value
    )
    # How often a worker has claimed the job. It also identifies the claim: a worker that lost its
    # job to another one can no longer change it.
    attempts: Mapped[int] = mapped_column(default=0, server_default="0")
    # A QUEUED job is not started before this. Later than created_at only when it is tried again.
    available_at: Mapped[datetime] = mapped_column(server_default=func.now())
    # A PROCESSING job whose lease has passed lost its worker and can be recovered.
    lease_expires_at: Mapped[datetime | None]

    # Encrypted, and removed as soon as the job ends.
    encrypted_password: Mapped[str | None] = mapped_column(Text)

    storage_key: Mapped[str] = mapped_column(String(512))
    # Prefix of the result files; see app/ocr/results.py for their names.
    result_storage_key: Mapped[str | None] = mapped_column(String(512))
    page_count: Mapped[int | None]
    # What the client should know about the result: code, page number and message.
    warnings: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB)

    created_at: Mapped[datetime] = mapped_column(server_default=func.now())
    started_at: Mapped[datetime | None]
    completed_at: Mapped[datetime | None]
    processing_duration: Mapped[float | None]  # seconds
    # Set once retention has deleted the uploaded file, and then everything else.
    upload_deleted_at: Mapped[datetime | None]
    files_deleted_at: Mapped[datetime | None]

    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)
