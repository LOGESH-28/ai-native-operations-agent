import asyncio

from alembic import context
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.config import get_settings, to_async_url

config = context.config
MIGRATION_LOCK = 727001  # serialises concurrent `alembic upgrade` (api entrypoint vs `make seed`)


def _run(connection):
    connection.execute(text("SELECT pg_advisory_lock(:k)"), {"k": MIGRATION_LOCK})
    connection.commit()  # session-level lock survives the commit; keeps alembic's own tx clean
    context.configure(connection=connection, target_metadata=None)
    with context.begin_transaction():
        context.run_migrations()
    connection.commit()


async def _main():
    engine = create_async_engine(to_async_url(get_settings().database_url))
    async with engine.connect() as conn:
        await conn.run_sync(_run)
    await engine.dispose()


if context.is_offline_mode():
    raise SystemExit("offline mode is not supported")
asyncio.run(_main())
