"""Service configuration, read from environment variables (and `.env` in development).

Secrets have no defaults, so a missing one stops the process at start-up.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    service_name: str = "ocr-service"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Where this process serves its Prometheus metrics. Not set: nowhere.
    metrics_port: int | None = None

    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "ocr"
    postgres_user: str = "ocr"
    postgres_password: SecretStr
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_seconds: float = Field(default=10.0, gt=0)

    redis_host: str = "localhost"
    redis_port: int = 6379
    redis_db: int = Field(default=0, ge=0)
    redis_password: SecretStr

    s3_endpoint_url: str = "http://localhost:8333"
    s3_region: str = "us-east-1"
    s3_bucket: str = "ocr-documents"
    s3_access_key: SecretStr
    s3_secret_key: SecretStr
    s3_max_connections: int = Field(default=32, ge=1)
    s3_connect_timeout_seconds: float = Field(default=3.0, gt=0)
    s3_read_timeout_seconds: float = Field(default=30.0, gt=0)

    # Encrypts document passwords between submission and processing.
    document_password_key: SecretStr = Field(min_length=32)

    celery_queue: str = "ocr"

    # How often a job may start. Only temporary failures and lost workers lead to another attempt.
    job_max_attempts: int = Field(default=3, ge=1)

    @property
    def database_url(self) -> URL:
        return URL.create(
            "postgresql+psycopg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )

    @property
    def redis_url(self) -> str:
        """Contains the password: never log it."""
        return URL.create(
            "redis",
            username="default",
            password=self.redis_password.get_secret_value(),
            host=self.redis_host,
            port=self.redis_port,
            database=str(self.redis_db),
        ).render_as_string(hide_password=False)


class ApiSettings(Settings):
    """Settings only the API and the operator commands need. Workers handle untrusted documents, so
    they are not given the key pepper."""

    # Keys the hashes of API keys: without it, a copy of the database cannot be used to check keys.
    api_key_pepper: SecretStr = Field(min_length=32)

    docs_enabled: bool = True
    cors_allowed_origins: list[str] = Field(default_factory=list)
    readiness_timeout_seconds: float = Field(default=3.0, gt=0)

    max_upload_bytes: int = Field(default=50 * 1024 * 1024, gt=0)
    # Both per-client limits can be overridden for one client in the database.
    requests_per_minute: int = Field(default=60, ge=1)
    max_queued_jobs_per_client: int = Field(default=100, ge=1)
    max_queued_jobs_total: int = Field(default=1000, ge=1)


class WorkerSettings(Settings):
    """Settings only the OCR workers need."""

    ocr_backend: Literal["ocria-nano", "tesseract"] = "ocria-nano"
    # Both multiply with the number of worker processes: keep the product near the number of cores.
    ocr_threads: int = Field(default=1, ge=1)
    ocr_parallel_pages: int = Field(default=1, ge=1)

    max_pages: int = Field(default=200, ge=1)
    # Limits the memory needed to decode an image. An A3 page at 600 DPI has 70 million pixels.
    max_image_pixels: int = Field(default=100_000_000, ge=1)
    # For spreadsheets, CSV and TSV.
    max_table_cells: int = Field(default=500_000, ge=1)
    conversion_timeout_seconds: float = Field(default=120.0, gt=0)
    ocr_timeout_seconds: float = Field(default=600.0, gt=0)

    # For each process that opens a document; one that needs more fails. 3 GB is enough for a page
    # of any size.
    process_memory_bytes: int = Field(default=3 * 1024**3, ge=512 * 1024**2)

    # A worker renews its claim on a job while it works. If the worker dies, the job waits this long
    # before it is given to another one.
    job_lease_seconds: float = Field(default=120.0, ge=1)
    # Before the second attempt; twice as long before the third, and so on.
    job_retry_delay_seconds: float = Field(default=30.0, ge=0)

    @property
    def job_time_limit_seconds(self) -> float:
        """A worker process that exceeds it is killed. The margin is for moving files."""
        return self.conversion_timeout_seconds + self.ocr_timeout_seconds + 300


class MaintenanceSettings(Settings):
    """Settings only the maintenance process needs."""

    recovery_interval_seconds: float = Field(default=15.0, gt=0)
    cleanup_interval_seconds: float = Field(default=3600.0, gt=0)
    upload_retention_hours: float = Field(default=24.0, gt=0)
    result_retention_hours: float = Field(default=168.0, gt=0)


@lru_cache
def get_settings() -> Settings:
    return Settings()


@lru_cache
def get_api_settings() -> ApiSettings:
    return ApiSettings()


@lru_cache
def get_worker_settings() -> WorkerSettings:
    return WorkerSettings()


@lru_cache
def get_maintenance_settings() -> MaintenanceSettings:
    return MaintenanceSettings()
