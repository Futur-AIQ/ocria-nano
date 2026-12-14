"""Operator commands: `python -m app.cli <command>`."""

import argparse
import sys
from datetime import UTC, datetime, timedelta

import structlog
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.logging import configure_logging
from app.core.security import generate_api_key
from app.core.settings import Settings, get_api_settings, get_settings
from app.db.models import ApiClient, ApiKey
from app.db.session import create_sync_engine
from app.storage.s3 import ObjectStorage

logger = structlog.get_logger(__name__)


def init_storage(settings: Settings) -> None:
    storage = ObjectStorage(settings)
    created = storage.ensure_bucket()
    logger.info("storage_ready", bucket=storage.bucket, created=created)


def create_client(
    session: Session, name: str, requests_per_minute: int | None, max_queued_jobs: int | None
) -> None:
    session.add(
        ApiClient(
            name=name, requests_per_minute=requests_per_minute, max_queued_jobs=max_queued_jobs
        )
    )
    try:
        session.commit()
    except IntegrityError:
        sys.exit(f"A client named {name!r} already exists.")
    print(f"Created client {name!r}. Next: create-key {name}")


def create_key(session: Session, client_name: str, expires_in_days: int | None) -> None:
    key = generate_api_key(get_api_settings().api_key_pepper)
    expires_at = datetime.now(UTC) + timedelta(days=expires_in_days) if expires_in_days else None
    session.add(
        ApiKey(
            client_id=_client(session, client_name).id,
            prefix=key.prefix,
            key_hash=key.key_hash,
            expires_at=expires_at,
        )
    )
    session.commit()
    print("Store this key now. It cannot be shown again.", file=sys.stderr)
    print(key.value)


def list_keys(session: Session) -> None:
    rows = session.execute(
        select(ApiClient, ApiKey)
        .outerjoin(ApiKey, ApiKey.client_id == ApiClient.id)
        .order_by(ApiClient.name, ApiKey.created_at)
    )
    for client, key in rows:
        print(
            f"{client.name}\t{key.prefix if key else '-'}\t{_key_state(key) if key else 'no key'}"
        )


def revoke_key(session: Session, prefix: str) -> None:
    key = session.scalar(select(ApiKey).where(ApiKey.prefix == prefix))
    if key is None:
        sys.exit(f"There is no key with the prefix {prefix!r}.")
    key.revoked_at = key.revoked_at or datetime.now(UTC)
    session.commit()
    print(f"Revoked key {prefix}.")


def _client(session: Session, name: str) -> ApiClient:
    client = session.scalar(select(ApiClient).where(ApiClient.name == name))
    if client is None:
        sys.exit(f"There is no client named {name!r}. Create it with create-client.")
    return client


def _key_state(key: ApiKey) -> str:
    if key.revoked_at is not None:
        return "revoked"
    if key.expires_at is None:
        return "active"
    state = "expired" if key.expires_at <= datetime.now(UTC) else "active until"
    return f"{state} {key.expires_at:%Y-%m-%d}"


def _positive(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.cli")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init-storage", help="create the storage bucket if it does not exist")

    command = commands.add_parser("create-client", help="register an application")
    command.add_argument("name")
    command.add_argument("--requests-per-minute", type=_positive)
    command.add_argument("--max-queued-jobs", type=_positive)

    command = commands.add_parser("create-key", help="create an API key for a client")
    command.add_argument("client_name")
    command.add_argument("--expires-in-days", type=_positive)

    commands.add_parser("list-keys", help="show every client and the state of its keys")
    command = commands.add_parser("revoke-key", help="stop a key from working")
    command.add_argument("prefix", help="the 12 characters after 'ocr_'")
    return parser


def main() -> None:
    arguments = vars(_parser().parse_args())
    command = arguments.pop("command")
    settings = get_settings()
    configure_logging(level=settings.log_level, service=f"{settings.service_name}-cli")
    if command == "init-storage":
        init_storage(settings)
        return
    actions = {
        "create-client": create_client,
        "create-key": create_key,
        "list-keys": list_keys,
        "revoke-key": revoke_key,
    }
    with Session(create_sync_engine(settings)) as session:
        actions[command](session, **arguments)


if __name__ == "__main__":
    main()
