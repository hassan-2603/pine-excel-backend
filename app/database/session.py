from typing import AsyncGenerator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.database.base import Base

_engine: AsyncEngine | None = None
_session_factory: async_sessionmaker[AsyncSession] | None = None


def init_engine(database_url: str | None = None) -> AsyncEngine:
    global _engine, _session_factory
    url = database_url or get_settings().database_url
    kwargs = {"echo": False, "future": True}
    if url.startswith("postgresql"):
        kwargs["pool_pre_ping"] = True
        kwargs["pool_size"] = 10
        kwargs["max_overflow"] = 20
    _engine = create_async_engine(url, **kwargs)
    _session_factory = async_sessionmaker(bind=_engine, expire_on_commit=False, class_=AsyncSession)
    return _engine


def get_engine() -> AsyncEngine:
    if _engine is None:
        return init_engine()
    return _engine


def get_session_factory() -> async_sessionmaker[AsyncSession]:
    if _session_factory is None:
        init_engine()
    assert _session_factory is not None
    return _session_factory


async def create_all_tables() -> None:
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # Safe additive schema upgrades for existing PostgreSQL deployments
        if engine.dialect.name == "postgresql":
            await conn.execute(
                text("ALTER TABLE trading_strategies ADD COLUMN IF NOT EXISTS trade_mode VARCHAR(32) NOT NULL DEFAULT 'OPTIONS_INTRADAY'")
            )
            await conn.execute(
                text("ALTER TABLE trading_strategies ADD COLUMN IF NOT EXISTS target_levels_above INTEGER NOT NULL DEFAULT 2")
            )
            await conn.execute(
                text("ALTER TABLE trading_strategies ADD COLUMN IF NOT EXISTS sl_levels_below INTEGER NOT NULL DEFAULT 1")
            )
            await conn.execute(
                text("ALTER TABLE trading_strategies ADD COLUMN IF NOT EXISTS daily_target NUMERIC(18, 4) NOT NULL DEFAULT 50000")
            )
            await conn.execute(
                text("ALTER TABLE trading_strategies ADD COLUMN IF NOT EXISTS use_manual_reference_price BOOLEAN NOT NULL DEFAULT FALSE")
            )
            await conn.execute(
                text("ALTER TABLE trading_strategies ADD COLUMN IF NOT EXISTS manual_reference_price NUMERIC(18, 6) NULL")
            )


async def get_db_session() -> AsyncGenerator[AsyncSession, None]:
    factory = get_session_factory()
    async with factory() as session:
        yield session
