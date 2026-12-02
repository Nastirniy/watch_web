import asyncio
import os
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

from app.backend.config import settings
from app.backend.migrations.support.autogenerate import include_object
from app.backend.models import *
from sqlmodel import SQLModel

config = context.config

if config.config_file_name is not None:
    # The app runs migrations in its own process at startup: keep the loggers it already has (uvicorn's), or the
    # console goes silent after the last migration and the server looks hung (tests/migrations/test_migrations.py)
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = SQLModel.metadata

# WATCH_WEB_ALEMBIC_URL lets tests and one-off checks run migrations against
# another database (for example an in-memory sqlite file) without touching config.
config.set_main_option(
    "sqlalchemy.url",
    os.environ.get("WATCH_WEB_ALEMBIC_URL", settings.database.url),
)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    url = config.get_main_option("sqlalchemy.url")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        compare_server_default=True,
        # autogenerate leaves out the tables the migrations own (logs, *_v1): never propose dropping them
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        compare_server_default=True,
        # autogenerate leaves out the tables the migrations own (logs, *_v1): never propose dropping them
        include_object=include_object,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode."""
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
