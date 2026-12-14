"""Connections shared by all requests, opened at start-up and closed at shutdown."""

from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.core.security import PasswordCipher
from app.core.settings import ApiSettings
from app.db.session import create_engine, create_session_factory
from app.storage.s3 import ObjectStorage
from app.worker.queue import JobQueue


@dataclass(frozen=True)
class Resources:
    settings: ApiSettings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    redis: Redis
    storage: ObjectStorage
    queue: JobQueue
    password_cipher: PasswordCipher

    @classmethod
    def create(cls, settings: ApiSettings) -> "Resources":
        engine = create_engine(settings)
        return cls(
            settings=settings,
            engine=engine,
            session_factory=create_session_factory(engine),
            redis=Redis.from_url(
                settings.redis_url,
                socket_connect_timeout=settings.readiness_timeout_seconds,
                socket_timeout=settings.readiness_timeout_seconds,
            ),
            storage=ObjectStorage(settings),
            queue=JobQueue(settings),
            password_cipher=PasswordCipher(settings.document_password_key),
        )

    async def close(self) -> None:
        await self.redis.aclose()
        self.queue.close()
        await self.engine.dispose()
        self.storage.close()


def get_resources(request: Request) -> Resources:
    return request.app.state.resources


ResourcesDep = Annotated[Resources, Depends(get_resources)]
