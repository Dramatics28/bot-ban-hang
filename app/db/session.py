from collections.abc import AsyncIterator
from datetime import UTC

from sqlalchemy import event
from sqlalchemy.dialects.sqlite import DATETIME as SQLITE_DATETIME
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.types import DateTime

from app.core.config import get_settings


class _UTCDateTime(SQLITE_DATETIME):
    """SQLite has no time zones: values are stored as UTC and read back as aware UTC,
    matching what PostgreSQL returned so existing datetime comparisons keep working."""

    def bind_processor(self, dialect):
        parent = super().bind_processor(dialect)

        def process(value):
            if value is not None and value.tzinfo is not None:
                value = value.astimezone(UTC)
            return parent(value) if parent else value

        return process

    def result_processor(self, dialect, coltype):
        parent = super().result_processor(dialect, coltype)

        def process(value):
            value = parent(value) if parent else value
            if value is not None and self.timezone and value.tzinfo is None:
                value = value.replace(tzinfo=UTC)
            return value

        return process


settings = get_settings()
_is_sqlite = settings.database_url.startswith("sqlite")
if _is_sqlite:
    # Web (CGI) and the cron runner write at the same time: wait for the lock instead of failing.
    engine = create_async_engine(settings.database_url, connect_args={"timeout": 30})
    engine.dialect.colspecs = {**engine.dialect.colspecs, DateTime: _UTCDateTime}

    @event.listens_for(engine.sync_engine, "connect")
    def _sqlite_pragmas(dbapi_connection, _record) -> None:
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()
else:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
