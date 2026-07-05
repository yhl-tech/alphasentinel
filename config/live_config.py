"""
运行时生效配置。

数据库里的 StrategyConfig(is_active=True) 是用户可以通过 /api/strategy 或界面
修改的"生效配置"；任何读取失败(表不存在/无行/DB不可用)都静默回退到 .env 的
静态 settings，保证调用方永远能拿到可用值，不需要处理异常。
"""
from typing import TypedDict, List

from loguru import logger

from config.settings import settings


class EffectiveConfig(TypedDict):
    watched_coins: List[str]
    quiet_start_hour: int
    quiet_end_hour: int
    daily_push_limit: int
    push_min_level: str
    execution_mode: str


def _static_defaults() -> EffectiveConfig:
    return {
        "watched_coins": list(settings.default_coins),
        "quiet_start_hour": settings.quiet_start_hour,
        "quiet_end_hour": settings.quiet_end_hour,
        "daily_push_limit": settings.daily_push_limit,
        "push_min_level": settings.push_min_level,
        "execution_mode": settings.execution_mode,
    }


async def get_effective_config() -> EffectiveConfig:
    defaults = _static_defaults()
    try:
        from storage.database import AsyncSessionLocal
        from storage.models import StrategyConfig
        from sqlalchemy import select

        async with AsyncSessionLocal() as db:
            cfg = (await db.execute(
                select(StrategyConfig).where(StrategyConfig.is_active == True).limit(1)
            )).scalar_one_or_none()
        if cfg is None:
            return defaults
        return {
            "watched_coins": list(cfg.watched_coins) if cfg.watched_coins else defaults["watched_coins"],
            "quiet_start_hour": cfg.quiet_start_hour if cfg.quiet_start_hour is not None else defaults["quiet_start_hour"],
            "quiet_end_hour": cfg.quiet_end_hour if cfg.quiet_end_hour is not None else defaults["quiet_end_hour"],
            "daily_push_limit": cfg.daily_push_limit if cfg.daily_push_limit is not None else defaults["daily_push_limit"],
            "push_min_level": cfg.push_min_level or defaults["push_min_level"],
            "execution_mode": cfg.execution_mode or defaults["execution_mode"],
        }
    except Exception as e:
        logger.debug(f"读取StrategyConfig失败，回退静态settings: {e}")
        return defaults
