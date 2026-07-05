"""
Redis 客户端
用于：推送冷却期管理、热点指标缓存、推送计数
"""
import json
from datetime import datetime
from typing import Optional, Any
import redis.asyncio as aioredis
from loguru import logger

from config.settings import settings


class RedisClient:
    def __init__(self):
        self._client: Optional[aioredis.Redis] = None

    async def connect(self):
        self._client = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
            max_connections=20,
        )
        await self._client.ping()
        logger.info("✅ Redis 连接正常")

    async def disconnect(self):
        if self._client:
            await self._client.close()

    @property
    def client(self) -> aioredis.Redis:
        if not self._client:
            raise RuntimeError("Redis 未连接，请先调用 connect()")
        return self._client

    # ─── 推送冷却期管理 ───────────────────────────────────
    async def set_signal_cooldown(self, coin_id: str, signal_type: str, ttl_seconds: int):
        """设置信号冷却期"""
        key = f"cooldown:{coin_id}:{signal_type}"
        await self.client.setex(key, ttl_seconds, "1")

    async def is_in_cooldown(self, coin_id: str, signal_type: str) -> bool:
        """检查是否在冷却期"""
        key = f"cooldown:{coin_id}:{signal_type}"
        return bool(await self.client.exists(key))

    # ─── 每日推送计数 ─────────────────────────────────────
    async def increment_daily_push_count(self) -> int:
        """增加今日推送计数，返回当前总数"""
        today = datetime.now().strftime("%Y%m%d")
        key = f"push_count:{today}"
        count = await self.client.incr(key)
        # 设置过期时间（48小时，确保跨日）
        await self.client.expire(key, 172800)
        return count

    async def get_daily_push_count(self) -> int:
        """获取今日推送总数"""
        today = datetime.now().strftime("%Y%m%d")
        key = f"push_count:{today}"
        val = await self.client.get(key)
        return int(val) if val else 0

    # ─── 热点指标缓存 ─────────────────────────────────────
    async def cache_indicator(self, coin_id: str, data: dict, ttl: int = 120):
        """缓存某币种最新指标（默认120秒TTL）"""
        key = f"indicator:{coin_id}"
        await self.client.setex(key, ttl, json.dumps(data))

    async def get_cached_indicator(self, coin_id: str) -> Optional[dict]:
        """获取缓存的指标"""
        key = f"indicator:{coin_id}"
        val = await self.client.get(key)
        return json.loads(val) if val else None

    # ─── 市场状态缓存 ─────────────────────────────────────
    async def cache_market_state(self, data: dict, ttl: int = 300):
        """缓存全局市场状态（5分钟）"""
        await self.client.setex("market:state", ttl, json.dumps(data))

    async def get_market_state(self) -> Optional[dict]:
        val = await self.client.get("market:state")
        return json.loads(val) if val else None

    # ─── L0红色警报去重 ───────────────────────────────────
    async def set_l0_alert_sent(self, alert_type: str, ttl: int = 300):
        """标记L0警报已发送（5分钟内不重复推送同类型）"""
        key = f"l0_alert:{alert_type}"
        await self.client.setex(key, ttl, "1")

    async def is_l0_alert_sent(self, alert_type: str) -> bool:
        key = f"l0_alert:{alert_type}"
        return bool(await self.client.exists(key))

    # ─── 通用 KV ──────────────────────────────────────────
    async def set(self, key: str, value: Any, ttl: Optional[int] = None):
        val = json.dumps(value) if not isinstance(value, str) else value
        if ttl:
            await self.client.setex(key, ttl, val)
        else:
            await self.client.set(key, val)

    async def get(self, key: str) -> Optional[str]:
        return await self.client.get(key)


# 全局单例
redis_client = RedisClient()
