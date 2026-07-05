"""
回测数据加载器（V3.1 新增）
从免费公开源拉取回测所需的三类历史数据：
- Binance 现货K线（真实OHLCV）
- Binance 历史资金费率（每8小时）
- alternative.me 恐惧贪婪指数历史（每日）

用法示例：
    from backtest.data_loader import load_backtest_data
    price_df, funding_df, fgi_df = await load_backtest_data(
        "BTC", datetime(2025, 7, 1, tzinfo=timezone.utc),
        datetime(2026, 6, 30, tzinfo=timezone.utc), interval="4h",
    )
"""
from datetime import datetime, timezone
from typing import Optional
import pandas as pd
from loguru import logger

from crawler.binance_data import BinanceKlinesCrawler, BinanceFundingCrawler, SYMBOL_MAP
from crawler.base import BaseCrawler

SPOT_BASE = "https://api.binance.com"

_INTERVAL_MS = {
    "15m": 15 * 60 * 1000,
    "1h": 3600 * 1000,
    "4h": 4 * 3600 * 1000,
    "1d": 24 * 3600 * 1000,
}


class _KlinePager(BaseCrawler):
    source_name = "binance_klines_history"

    async def fetch(self):  # pragma: no cover - 满足抽象基类
        return []

    async def fetch_range(self, symbol: str, interval: str, start_ms: int, end_ms: int) -> list:
        out = []
        cursor = start_ms
        step = _INTERVAL_MS.get(interval, 3600 * 1000)
        while cursor < end_ms:
            data = await self._fetch(
                f"{SPOT_BASE}/api/v3/klines",
                params={
                    "symbol": symbol, "interval": interval,
                    "startTime": cursor, "endTime": end_ms, "limit": 1000,
                },
            )
            if not isinstance(data, list) or not data:
                break
            out.extend(data)
            last_open = data[-1][0]
            if last_open <= cursor:
                break
            cursor = last_open + step
            if len(data) < 1000:
                break
        return out


async def load_klines(coin_id: str, start: datetime, end: datetime, interval: str = "1h") -> pd.DataFrame:
    symbol = SYMBOL_MAP.get(coin_id)
    if not symbol:
        raise ValueError(f"未知币种: {coin_id}")
    async with _KlinePager() as pager:
        raw = await pager.fetch_range(
            symbol, interval,
            int(start.timestamp() * 1000), int(end.timestamp() * 1000),
        )
    rows = [{
        "ts": datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc),
        "open": float(k[1]), "high": float(k[2]), "low": float(k[3]),
        "close": float(k[4]), "volume": float(k[5]),
    } for k in raw]
    df = pd.DataFrame(rows).set_index("ts").sort_index()
    df = df[~df.index.duplicated(keep="last")]
    logger.info(f"[回测数据] {coin_id} {interval} K线: {len(df)} 根")
    return df


async def load_funding_history(coin_id: str, start: datetime, end: datetime) -> Optional[pd.DataFrame]:
    try:
        async with BinanceFundingCrawler() as crawler:
            rows = await crawler.fetch_history(
                coin_id, int(start.timestamp() * 1000), int(end.timestamp() * 1000)
            )
        if not rows:
            return None
        df = pd.DataFrame(rows).set_index("ts").sort_index()
        logger.info(f"[回测数据] {coin_id} 历史资金费率: {len(df)} 条")
        return df
    except Exception as e:
        logger.warning(f"[回测数据] 历史资金费率获取失败（该维度将不参与评分）: {e}")
        return None


class _FGIFetcher(BaseCrawler):
    source_name = "fgi_history"

    async def fetch(self):  # pragma: no cover
        return []

    async def fetch_all(self) -> list:
        data = await self._fetch("https://api.alternative.me/fng/", params={"limit": 0})
        return (data or {}).get("data", [])


async def load_fgi_history(start: datetime, end: datetime) -> Optional[pd.DataFrame]:
    """恐惧贪婪指数全量历史（免费）"""
    try:
        async with _FGIFetcher() as f:
            raw = await f.fetch_all()
        rows = []
        for item in raw:
            ts = datetime.fromtimestamp(int(item["timestamp"]), tz=timezone.utc)
            if start <= ts <= end:
                rows.append({"ts": ts, "value": float(item["value"])})
        if not rows:
            return None
        df = pd.DataFrame(rows).set_index("ts").sort_index()
        logger.info(f"[回测数据] 恐惧贪婪指数: {len(df)} 条")
        return df
    except Exception as e:
        logger.warning(f"[回测数据] FGI历史获取失败（该维度将不参与评分）: {e}")
        return None


async def load_backtest_data(coin_id: str, start: datetime, end: datetime, interval: str = "1h"):
    price_df = await load_klines(coin_id, start, end, interval)
    funding_df = await load_funding_history(coin_id, start, end)
    fgi_df = await load_fgi_history(start, end)
    return price_df, funding_df, fgi_df
