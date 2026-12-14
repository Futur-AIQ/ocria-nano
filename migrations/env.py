from alembic import context
from sqlalchemy import create_engine, pool

from app.core.logging import configure_logging
from app.core.settings import get_settings
from app.db.models import Base

settings = get_settings()


def run_migrations() -> None:
    engine = create_engine(settings.database_url, poolclass=pool.NullPool)
    with engine.connect() as connection:
        context.configure(connection=connection, target_metadata=Base.metadata)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    raise SystemExit("Offline migrations are not supported.")
configure_logging(level=settings.log_level, service=f"{settings.service_name}-migrate")
run_migrations()
