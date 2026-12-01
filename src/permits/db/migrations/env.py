"""Run Postgres migrations using the configured database."""

from alembic import context
from sqlalchemy import create_engine, make_url
from sqlalchemy.pool import NullPool

from permits.core.config import load_settings


def run_migrations() -> None:
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    context.configure(dialect_name="postgresql")
    run_migrations()
else:
    url = make_url(load_settings().database_url.get_secret_value()).set(
        drivername="postgresql+psycopg"
    )
    engine = create_engine(
        url, poolclass=NullPool, connect_args={"connect_timeout": 10}
    )
    with engine.connect() as connection:
        context.configure(connection=connection)
        run_migrations()
