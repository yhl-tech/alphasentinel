"""
Binance 公开数据采集（V3.1 新增）
替代「价格快照拼伪K线」和「CoinGecko derivatives 曲线救国拿资金费率」两个旧方案。

全部使用免费公开端点，无需 API Key：
- 现货K线:     GET https://api.binance.com/api/v3/klines
- 资金费率:    GET https://fapi.binance.com/fapi/v1/premiumIndex   （全市场一次拿完）
- 历史费率:    GET https://fapi.binance.com/fapi/v1/fundingRate    （回测用）
- 持仓量历史:  GET https://fapi.binance.com/futures/data/openInterestHist

注意：Binance 公共端点有频率限制（weight制），本模块的调用频率
（K线每15分钟、费率每5分钟）远低于限制，正常使用不会触发。
"""
from datetime import datetime, timezone
from typing import Optional
from loguru import logger

from crawler.base import BaseCrawler
from config.settings import settings

SPOT_BASE = "https://api.binance.com"
FUT_BASE = "https://fapi.binance.com"

# 币种ID → Binance 现货/合约交易对
SYMBOL_MAP = {
    "BTC": "BTCUSDT",
    "ETH": "ETHUSDT",
    "BNB": "BNBUSDT",
    "SOL": "SOLUSDT",
    "XRP": "XRPUSDT",
    "ADA": "ADAUSDT",
    "AVAX": "AVAXUSDT",
    "DOT": "DOTUSDT",
    "MATIC": "POLUSDT",   # MATIC 已迁移为 POL
    "LINK": "LINKUSDT",
}


def resolve_symbol(coin_id: str) -> str:
    """coin_id -> Binance USDT交易对。已知的用映射,未知的(手动添加的任意币)直接拼USDT。"""
    return SYMBOL_MAP.get(coin_id, f"{coin_id}USDT")


# 运行时动态币种列表(手动监控 + 扫描命中),由调度器每轮注入
_dynamic_coins: list = []

# 核心监控币种(界面/数据库驱动),由调度器每轮从 StrategyConfig 注入;
# 未注入前(如进程刚启动)回退到 settings.default_coins
_core_coins_override: Optional[list] = None


def set_dynamic_coins(coins: list):
    global _dynamic_coins
    _dynamic_coins = list(coins)


def set_core_coins(coins: list):
    global _core_coins_override
    _core_coins_override = list(coins) if coins else None


def get_active_coins() -> list:
    """核心监控币种(DB驱动,静态settings.default_coins兜底) + 动态命中币种,去重保序"""
    core = _core_coins_override if _core_coins_override else settings.default_coins
    seen, out = set(), []
    for c in list(core) + list(_dynamic_coins):
        if c and c not in seen:
            seen.add(c)
            out.append(c)
    return out


class BinanceKlinesCrawler(BaseCrawler):
    """
    真实 OHLCV K线采集。
    interval 建议 1h（指标计算窗口=200根≈8天）；也可配置 4h/1d。
    """
    source_name = "binance_klines"

    def __init__(self, interval: Optional[str] = None, limit: int = 200):
        super().__init__()
        self.interval = interval or getattr(settings, "kline_interval", "1h")
        self.limit = limit

    async def fetch(self) -> list[dict]:
        results = []
        for coin_id in get_active_coins():
            symbol = resolve_symbol(coin_id)
            try:
                rows = await self.fetch_symbol(coin_id, symbol)
                results.extend(rows)
            except Exception as e:
                logger.warning(f"[K线] {coin_id} 采集失败: {e}")
        if results:
            logger.info(f"[K线] Binance {self.interval} 采集成功: {len(results)} 条")
        return results

    async def fetch_symbol(self, coin_id: str, symbol: str, limit: Optional[int] = None) -> list[dict]:
        data = await self._fetch(
            f"{SPOT_BASE}/api/v3/klines",
            params={"symbol": symbol, "interval": self.interval, "limit": limit or self.limit},
        )
        rows = []
        if not isinstance(data, list):
            return rows
        for k in data:
            # kline: [openTime, open, high, low, close, volume, closeTime, quoteVolume, ...]
            try:
                rows.append({
                    "coin_id": coin_id,
                    "ts": datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc).isoformat(),
                    "open": float(k[1]),
                    "high": float(k[2]),
                    "low": float(k[3]),
                    "close": float(k[4]),
                    "volume": float(k[5]),
                    "volume_usd": float(k[7]),
                    "source": f"binance_{self.interval}",
                    "is_closed": datetime.fromtimestamp(k[6] / 1000, tz=timezone.utc) <= datetime.now(timezone.utc),
                })
            except Exception:
                continue
        return rows


class BinanceFundingCrawler(BaseCrawler):
    """
    实时资金费率：/fapi/v1/premiumIndex 一次返回全市场，
    比逐币种请求或 CoinGecko derivatives 都快且准。
    """
    source_name = "binance_funding"

    async def fetch(self) -> list[dict]:
        try:
            data = await self._fetch(f"{FUT_BASE}/fapi/v1/premiumIndex")
        except Exception as e:
            logger.warning(f"[资金费率] Binance 采集失败: {e}")
            return []

        by_symbol = {}
        if isinstance(data, list):
            for item in data:
                by_symbol[item.get("symbol", "")] = item

        ts = datetime.now(timezone.utc).isoformat()
        results = []
        for coin_id in get_active_coins():
            symbol = resolve_symbol(coin_id)
            item = by_symbol.get(symbol)
            if not item:
                continue
            try:
                rate = float(item.get("lastFundingRate"))
            except (TypeError, ValueError):
                continue
            results.append({
                "coin_id": coin_id,
                "exchange": "binance",
                "rate": rate,
                "mark_price": float(item.get("markPrice", 0) or 0),
                "ts": ts,
                "funding_rate_source": "real",
            })
        if results:
            logger.info(f"[资金费率] Binance 采集成功: {len(results)} 个币种")
        return results

    async def fetch_history(self, coin_id: str, start_ms: int, end_ms: int) -> list[dict]:
        """历史资金费率（回测用，每8小时一条）"""
        symbol = resolve_symbol(coin_id)
        out = []
        cursor = start_ms
        while cursor < end_ms:
            data = await self._fetch(
                f"{FUT_BASE}/fapi/v1/fundingRate",
                params={"symbol": symbol, "startTime": cursor, "endTime": end_ms, "limit": 1000},
            )
            if not isinstance(data, list) or not data:
                break
            for item in data:
                out.append({
                    "ts": datetime.fromtimestamp(item["fundingTime"] / 1000, tz=timezone.utc),
                    "rate": float(item["fundingRate"]),
                })
            last = data[-1]["fundingTime"]
            if last <= cursor:
                break
            cursor = last + 1
            if len(data) < 1000:
                break
        return out


class BinanceOpenInterestCrawler(BaseCrawler):
    """
    持仓量（OI）及 24h 变化率：/futures/data/openInterestHist
    period=1h, limit=25 → 用首尾计算 oi_change_pct。
    """
    source_name = "binance_oi"

    async def fetch(self) -> list[dict]:
        results = []
        for coin_id in get_active_coins():
            symbol = resolve_symbol(coin_id)
            try:
                data = await self._fetch(
                    f"{FUT_BASE}/futures/data/openInterestHist",
                    params={"symbol": symbol, "period": "1h", "limit": 25},
                )
                if not isinstance(data, list) or len(data) < 2:
                    continue
                first = float(data[0]["sumOpenInterestValue"])
                last = float(data[-1]["sumOpenInterestValue"])
                change_pct = (last - first) / first * 100 if first > 0 else 0.0
                results.append({
                    "coin_id": coin_id,
                    "oi_usd": last,
                    "oi_change_pct": round(change_pct, 3),
                    "ts": datetime.now(timezone.utc).isoformat(),
                })
            except Exception as e:
                logger.debug(f"[OI] {coin_id} 采集失败: {e}")
        if results:
            logger.info(f"[OI] Binance 采集成功: {len(results)} 个币种")
        return results
