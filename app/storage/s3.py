"""Object storage over the S3 API. SeaweedFS is the default server, but nothing here depends on it.

boto3 is synchronous: call these methods through `asyncio.to_thread` from the API.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.core.settings import Settings

_CHUNK_BYTES = 64 * 1024


class StorageError(Exception):
    """Object storage did not complete the operation."""


@contextmanager
def _storage_errors() -> Iterator[None]:
    try:
        yield
    except (BotoCoreError, ClientError) as exc:
        raise StorageError(type(exc).__name__) from exc


@dataclass(frozen=True)
class StoredObject:
    size: int
    _body: Any

    def chunks(self) -> Iterator[bytes]:
        try:
            yield from self._body.iter_chunks(_CHUNK_BYTES)
        finally:
            self._body.close()


class ObjectStorage:
    def __init__(self, settings: Settings) -> None:
        self.bucket = settings.s3_bucket
        self._client = boto3.client(
            "s3",
            endpoint_url=settings.s3_endpoint_url,
            region_name=settings.s3_region,
            aws_access_key_id=settings.s3_access_key.get_secret_value(),
            aws_secret_access_key=settings.s3_secret_key.get_secret_value(),
            config=Config(
                signature_version="s3v4",
                connect_timeout=settings.s3_connect_timeout_seconds,
                read_timeout=settings.s3_read_timeout_seconds,
                max_pool_connections=settings.s3_max_connections,
                retries={"mode": "standard", "max_attempts": 3},
                s3={"addressing_style": "path"},
                # Send optional checksums only where S3 requires them; not every S3-compatible
                # server supports the newer default.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def ensure_bucket(self) -> bool:
        """Create the bucket if it does not exist. Returns whether it was created."""
        try:
            self._client.head_bucket(Bucket=self.bucket)
            return False
        except ClientError as exc:
            if exc.response["ResponseMetadata"]["HTTPStatusCode"] != 404:
                raise
        self._client.create_bucket(Bucket=self.bucket)
        return True

    def check(self) -> None:
        """Raise unless the bucket is reachable with the configured credentials."""
        self._client.head_bucket(Bucket=self.bucket)

    def put(self, key: str, file: BinaryIO, content_type: str) -> None:
        file.seek(0)
        with _storage_errors():
            self._client.put_object(
                Bucket=self.bucket, Key=key, Body=file, ContentType=content_type
            )

    def open(self, key: str) -> StoredObject:
        with _storage_errors():
            response = self._client.get_object(Bucket=self.bucket, Key=key)
        return StoredObject(size=response["ContentLength"], _body=response["Body"])

    def download(self, key: str, target: Path) -> None:
        with _storage_errors(), target.open("wb") as file:
            for chunk in self.open(key).chunks():
                file.write(chunk)

    def list(self, prefix: str) -> Iterator[tuple[str, datetime]]:
        """The key and the modification time of every object whose key starts with `prefix`."""
        with _storage_errors():
            pages = self._client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
            for page in pages:
                for item in page.get("Contents", []):
                    yield item["Key"], item["LastModified"]

    def delete_all(self, prefix: str) -> None:
        for key in [key for key, _ in self.list(prefix)]:
            self.delete(key)

    def delete(self, key: str) -> None:
        """Delete an object. Succeeds when it does not exist."""
        with _storage_errors():
            self._client.delete_object(Bucket=self.bucket, Key=key)

    def close(self) -> None:
        self._client.close()
