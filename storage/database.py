"""
数据库连接管理
使用 SQLAlchemy 异步引擎 + asyncpg 驱动
"""
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy import text
from loguru import logger

from config.settings import settings


class Base(DeclarativeBase):
    pass


# 全局异步引擎
engine = create_async_engine(
    settings.database_url,
    echo=settings.environment == "development",
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,
    pool_recycle=3600,
)

AsyncSessionLocal = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
    autocommit=False,
    autoflush=False,
)


async def get_db() -> AsyncSession:
    """FastAPI 依赖注入 - 获取数据库会话"""
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()


async def check_db_connection() -> bool:
    """检查数据库连接是否正常"""
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        logger.info("✅ PostgreSQL 连接正常")
        return True
    except Exception as e:
        logger.error(f"❌ PostgreSQL 连接失败: {e}")
        return False


async def close_db():
    """关闭数据库连接池"""
    await engine.dispose()
    logger.info("数据库连接池已关闭")


async def ensure_schema():
    """幂等的建表+字段迁移。API 和调度器启动时都会调用,
    保证无论哪个进程先启动,表结构都完整。"""
    from storage.database import engine, Base
    from storage import models  # noqa: F401  确保所有模型已注册
    from sqlalchemy import text as _text
    alter_stmts = [
        "ALTER TABLE signals ADD COLUMN IF NOT EXISTS outcome_4h_pct FLOAT",
        "ALTER TABLE signals ADD COLUMN IF NOT EXISTS outcome_8h_pct FLOAT",
        "ALTER TABLE signals ADD COLUMN IF NOT EXISTS outcome_24h_pct FLOAT",
        "ALTER TABLE signals ADD COLUMN IF NOT EXISTS is_win BOOLEAN",
        "ALTER TABLE signals ADD COLUMN IF NOT EXISTS verified_at TIMESTAMPTZ",
        "ALTER TABLE indicators_snapshot ADD COLUMN IF NOT EXISTS regime VARCHAR(16)",
        "ALTER TABLE strategy_config ADD COLUMN IF NOT EXISTS execution_mode VARCHAR(8) DEFAULT 'off'",
    ]
    async with engine.begin() as conn:
        for stmt in alter_stmts:
            try:
                await conn.execute(_text(stmt))
            except Exception:
                pass
        await conn.run_sync(Base.metadata.create_all)


async def ensure_default_strategy_config():
    """幂等：保证存在一行 is_active=True 的 StrategyConfig，
    用当前 .env 的静态 settings 作为初始值播种，保证首次上线行为与现状一致。
    API 和调度器启动时都会调用。"""
    from storage.models import StrategyConfig
    from sqlalchemy import select as _select

    async with AsyncSessionLocal() as db:
        existing = (await db.execute(
            _select(StrategyConfig).where(StrategyConfig.is_active == True).limit(1)
        )).scalar_one_or_none()
        if existing is not None:
            return
        cfg = StrategyConfig(
            name="default",
            is_active=True,
            weight_technical=settings.weight_technical,
            weight_funding=settings.weight_funding,
            weight_sentiment=settings.weight_sentiment,
            weight_fundamental=settings.weight_fundamental,
            buy_threshold=settings.buy_threshold,
            sell_threshold=settings.sell_threshold,
            llm_confidence_min=settings.llm_confidence_threshold,
            push_min_level=settings.push_min_level,
            daily_push_limit=settings.daily_push_limit,
            quiet_start_hour=settings.quiet_start_hour,
            quiet_end_hour=settings.quiet_end_hour,
            execution_mode=settings.execution_mode,
            watched_coins=list(settings.default_coins),
        )
        db.add(cfg)
        await db.commit()
        logger.info("✅ 已播种默认策略配置(strategy_config)")
