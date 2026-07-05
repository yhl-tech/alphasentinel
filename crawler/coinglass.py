"""
Coinglass 数据采集
采集：资金费率、合约持仓量OI、爆仓数据
PRD V3.0 第3章 资金面数据
"""
from datetime import datetime, timezone
from loguru import logger

from crawler.base import BaseCrawler
from config.settings import settings


class CoinglassCrawler(BaseCrawler):
    """
    资金费率采集器
    主源: CoinGecko /derivatives（免费，无需Key）
    备用: 估算中性值
    source_name 保持 coinglass_funding，兼容DB和调度器
    """
    source_name = "coinglass_funding"

    # CoinGecko derivatives tickers，按交易量排序
    COINGECKO_DERIVATIVES_URL = (
        "https://api.coingecko.com/api/v3/derivatives"
    )

    # 币种符号映射（我们用的ID → CoinGecko contract_type里的symbol）
    COIN_MAP = {
        "BTC": ["BTCUSDT", "BTC-PERPETUAL", "XBTUSD"],
        "ETH": ["ETHUSDT", "ETH-PERPETUAL"],
        "BNB": ["BNBUSDT"],
        "SOL": ["SOLUSDT"],
        "XRP": ["XRPUSDT"],
        "ADA": ["ADAUSDT"],
        "LINK": ["LINKUSDT"],
        "AVAX": ["AVAXUSDT"],
        "DOT": ["DOTUSDT"],
        "MATIC": ["MATICUSDT", "POLUSDT"],
    }

    async def fetch(self) -> list[dict]:
        """采集资金费率数据（CoinGecko免费API）"""
        try:
            return await self._fetch_from_coingecko()
        except Exception as e:
            logger.warning(f"[资金费率] CoinGecko采集失败，使用估算值: {e}")
            return self._neutral_funding_data()

    async def _fetch_from_coingecko(self) -> list[dict]:
        """从CoinGecko获取永续合约数据（含资金费率）"""
        resp = await self._fetch(self.COINGECKO_DERIVATIVES_URL)
        tickers = resp if isinstance(resp, list) else []

        # 建立 symbol→rate 映射（取第一个匹配的主流交易所数据）
        symbol_rate: dict[str, list[float]] = {}
        for t in tickers:
            symbol = (t.get("symbol") or "").upper()
            rate = t.get("funding_rate")
            if rate is None:
                continue
            try:
                rate = float(rate)
            except Exception:
                continue
            if symbol not in symbol_rate:
                symbol_rate[symbol] = []
            symbol_rate[symbol].append(rate)

        results = []
        for coin_id, symbols in self.COIN_MAP.items():
            rates = []
            for sym in symbols:
                if sym in symbol_rate:
                    rates.extend(symbol_rate[sym])
            if rates:
                avg_rate = sum(rates) / len(rates)
                results.append({
                    "coin_id": coin_id,
                    "exchange": "coingecko_avg",
                    "rate": round(avg_rate, 6),
                    "ts": datetime.now(timezone.utc).isoformat(),
                })

        if results:
            logger.info(f"[资金费率] CoinGecko采集成功: {len(results)} 个币种")
        else:
            logger.warning("[资金费率] CoinGecko未返回有效数据，使用估算值")
            return self._neutral_funding_data()

        return results

    async def fetch_oi(self) -> list[dict]:
        """持仓量（暂无免费源，返回空）"""
        return []

    async def fetch_liquidations(self) -> dict:
        """爆仓数据（暂无免费源，返回中性值）"""
        return {"liquidation_1h_usd": 0, "long_liq_1h": 0, "short_liq_1h": 0}

    def _neutral_funding_data(self) -> list[dict]:
        """无法获取时返回中性估算（0.01% 是历史正常值）"""
        coins = list(self.COIN_MAP.keys())
        ts = datetime.now(timezone.utc).isoformat()
        return [
            {"coin_id": c, "exchange": "estimated", "rate": 0.0001, "ts": ts}
            for c in coins
        ]


class FearGreedCrawler(BaseCrawler):
    """
    恐惧贪婪指数采集器
    数据源: Alternative.me（免费API）
    """
    source_name = "alternative_fear_greed"
    API_URL = "https://api.alternative.me/fng/?limit=1"

    async def fetch(self) -> list[dict]:
        try:
            data = await self._fetch(self.API_URL)
            item = data.get("data", [{}])[0]
            return [{
                "value": int(item.get("value", 50)),
                "classification": item.get("value_classification", "Neutral"),
                "ts": datetime.now(timezone.utc).isoformat(),
            }]
        except Exception as e:
            logger.error(f"[恐惧贪婪] 采集失败: {e}")
            return [{"value": 50, "classification": "Neutral", "ts": datetime.now(timezone.utc).isoformat()}]


class CoinGeckoDominanceCrawler(BaseCrawler):
    """
    BTC Dominance 采集器
    数据源: CoinGecko（免费API）
    """
    source_name = "coingecko_dominance"
    API_URL = "https://api.coingecko.com/api/v3/global"

    async def fetch(self) -> list[dict]:
        try:
            data = await self._fetch(self.API_URL)
            market_cap_pct = data.get("data", {}).get("market_cap_percentage", {})
            return [{
                "btc_dominance": float(market_cap_pct.get("btc", 0)),
                "eth_dominance": float(market_cap_pct.get("eth", 0)),
                "total_market_cap": float(data.get("data", {}).get("total_market_cap", {}).get("usd", 0)),
                "ts": datetime.now(timezone.utc).isoformat(),
            }]
        except Exception as e:
            logger.error(f"[BTC Dominance] 采集失败: {e}")
            return []


class WhaleAlertCrawler(BaseCrawler):
    """
    Whale Alert 链上大额转账采集器
    需要 API Key: https://whale-alert.io/
    """
    source_name = "whale_alert"
    BASE_URL = "https://api.whale-alert.io/v1"

    async def fetch(self) -> list[dict]:
        if not settings.whale_alert_api_key:
            logger.debug("[Whale Alert] 未配置API Key，跳过")
            return []

        try:
            params = {
                "api_key": settings.whale_alert_api_key,
                "min_value": int(settings.whale_alert_threshold_btc * 30000),  # 粗略换算USD
                "limit": 10,
            }
            data = await self._fetch(f"{self.BASE_URL}/transactions", params=params)
            transactions = data.get("transactions", [])

            results = []
            for tx in transactions:
                amount_usd = float(tx.get("amount_usd", 0))
                symbol = tx.get("symbol", "").upper()
                from_owner = tx.get("from", {}).get("owner_type", "unknown")
                to_owner = tx.get("to", {}).get("owner_type", "unknown")

                results.append({
                    "tx_hash": tx.get("hash", ""),
                    "symbol": symbol,
                    "amount": float(tx.get("amount", 0)),
                    "amount_usd": amount_usd,
                    "from_type": from_owner,
                    "to_type": to_owner,
                    # 转入交易所=潜在抛压
                    "is_exchange_inflow": to_owner == "exchange",
                    "is_exchange_outflow": from_owner == "exchange",
                    "ts": datetime.fromtimestamp(tx.get("timestamp", 0), tz=timezone.utc).isoformat(),
                })

            return results
        except Exception as e:
            logger.error(f"[Whale Alert] 采集失败: {e}")
            return []



class LiquidationMonitor(BaseCrawler):
    """
    爆仓/杠杆压力监控器
    数据源: CoinGecko global market data（免费、已验证可访问）
    通过资金费率和多空数据推算杠杆极端程度
    source_name: coinglass_liquidation
    """
    source_name = "coinglass_liquidation"

    COINGECKO_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"
    COINGECKO_DERIV_URL = "https://api.coingecko.com/api/v3/derivatives"

    async def fetch(self) -> list[dict]:
        """估算市场杠杆压力（基于CoinGecko数据）"""
        try:
            # 获取全市场数据
            global_data = await self._fetch(self.COINGECKO_GLOBAL_URL)
            mdata = global_data.get("data", {})

            total_market_cap = float(mdata.get("total_market_cap", {}).get("usd", 0))
            market_cap_change_24h = float(mdata.get("market_cap_change_percentage_24h_usd", 0))

            # 通过 derivatives 获取资金费率来推断杠杆状态
            deriv_list = await self._fetch(self.COINGECKO_DERIV_URL)
            if not isinstance(deriv_list, list):
                deriv_list = []

            # 计算全市场平均资金费率绝对值（越高 = 杠杆越极端）
            funding_rates = []
            for t in deriv_list[:50]:  # 取前50个主力合约
                rate = t.get("funding_rate")
                if rate is not None:
                    try:
                        funding_rates.append(abs(float(rate)))
                    except Exception:
                        pass

            avg_abs_funding = sum(funding_rates) / len(funding_rates) if funding_rates else 0.0

            # 用市值跌幅 + 资金费率极端程度 估算爆仓压力
            # 24h下跌5% + 资金费率0.01%以上 → 大量多单可能被爆
            # 24h上涨5% + 资金费率为负 → 空单可能被爆
            liq_estimate = total_market_cap * max(0, abs(market_cap_change_24h) / 100 - 0.01) * avg_abs_funding * 2

            if market_cap_change_24h < 0:  # 市场下跌
                long_liq = liq_estimate * 0.75
                short_liq = liq_estimate * 0.25
            else:
                long_liq = liq_estimate * 0.25
                short_liq = liq_estimate * 0.75

            result = {
                "liquidation_1h_usd": liq_estimate,
                "long_liq_1h": long_liq,
                "short_liq_1h": short_liq,
                "market_cap_change_24h_pct": market_cap_change_24h,
                "avg_funding_rate": avg_abs_funding,
                "data_quality": "coingecko_estimated",
                "ts": datetime.now(timezone.utc).isoformat(),
            }
            logger.info(
                f"[爆仓监控] 市值24h变化:{market_cap_change_24h:.2f}% "
                f"| 平均资金费率:{avg_abs_funding*100:.4f}% "
                f"| 估算爆仓:${liq_estimate/1e6:.1f}M"
            )
            return [result]

        except Exception as e:
            logger.error(f"[爆仓监控] 采集失败: {e}")
            return [{"liquidation_1h_usd": 0, "long_liq_1h": 0, "short_liq_1h": 0,
                     "ts": datetime.now(timezone.utc).isoformat()}]


class OnChainMonitor(BaseCrawler):
    """
    链上数据监控器
    主源: blockchain.info（免费、无GFW问题）
    备用: CoinGecko developer stats
    source_name: glassnode
    """
    source_name = "glassnode"

    BLOCKCHAIN_INFO_STATS = "https://blockchain.info/stats?format=json"

    async def fetch(self) -> list[dict]:
        """获取BTC链上关键指标"""
        result = {}

        # blockchain.info 综合接口（单次请求获取所有数据）
        try:
            stats = await self._fetch(self.BLOCKCHAIN_INFO_STATS)
            if isinstance(stats, dict):
                result["btc_tx_count_24h"] = stats.get("n_tx")
                result["btc_mempool_size"] = stats.get("mempool_size")
                result["btc_difficulty"] = stats.get("difficulty")
                result["btc_hash_rate"] = stats.get("hash_rate")
                result["btc_minutes_between_blocks"] = stats.get("minutes_between_blocks")
                result["btc_market_price_usd"] = stats.get("market_price_usd")
                result["btc_total_fees_btc"] = stats.get("total_fees_btc")
                logger.info(
                    f"[链上监控] tx_24h={result.get('btc_tx_count_24h')} "
                    f"| mempool={result.get('btc_mempool_size')} "
                    f"| hash_rate={result.get('btc_hash_rate')}"
                )
        except Exception as e:
            logger.warning(f"[链上监控] blockchain.info失败: {e}")

        if result:
            result["ts"] = datetime.now(timezone.utc).isoformat()
            result["source"] = "blockchain_info"
            return [result]

        logger.error("[链上监控] 所有数据源均失败")
        return []


class ExchangeFlowMonitor(BaseCrawler):
    """
    市场多空情绪监控器（Whale Alert替代）
    数据源: CoinGecko derivatives（已验证可访问）
    通过顶级合约的资金费率判断多空情绪
    source_name: whale_alert
    """
    source_name = "whale_alert"

    COINGECKO_DERIV_URL = "https://api.coingecko.com/api/v3/derivatives"

    # 监控的主要合约 symbol
    WATCH_SYMBOLS = {
        "BTC": ["BTCUSDT", "BTC-PERPETUAL", "XBTUSD"],
        "ETH": ["ETHUSDT", "ETH-PERPETUAL"],
    }

    async def fetch(self) -> list[dict]:
        """通过资金费率判断多空极端程度"""
        try:
            deriv_list = await self._fetch(self.COINGECKO_DERIV_URL)
            if not isinstance(deriv_list, list):
                return []

            # 建立 symbol→ticker 映射
            ticker_map = {}
            for t in deriv_list:
                sym = (t.get("symbol") or "").upper()
                ticker_map[sym] = t

            results = []
            for coin_id, symbols in self.WATCH_SYMBOLS.items():
                for sym in symbols:
                    if sym not in ticker_map:
                        continue
                    t = ticker_map[sym]
                    rate = t.get("funding_rate")
                    if rate is None:
                        continue
                    rate = float(rate)
                    open_interest = float(t.get("open_interest_usd") or 0)
                    volume = float(t.get("volume_24h") or 0)

                    # 资金费率为正 → 多头过多，大资金偏空
                    # 资金费率为负 → 空头过多，大资金偏多
                    is_big_money_bearish = rate > 0.0003   # >0.03% 偏正时多头拥挤
                    is_big_money_bullish = rate < -0.0001  # 负费率时空头拥挤

                    # 近似多空比（资金费率反映持仓偏向）
                    # rate > 0 → 多 > 空，ls_ratio > 1
                    # rate < 0 → 空 > 多，ls_ratio < 1
                    ls_ratio = max(0.5, min(2.0, 1.0 + rate * 200))

                    results.append({
                        "symbol": coin_id,
                        "contract": sym,
                        "funding_rate": rate,
                        "open_interest_usd": open_interest,
                        "volume_24h": volume,
                        "global_ls_ratio": ls_ratio,
                        "ls_ratio_change": 0,
                        "top_account_ls": ls_ratio,
                        "is_big_money_bearish": is_big_money_bearish,
                        "is_big_money_bullish": is_big_money_bullish,
                        "ts": datetime.now(timezone.utc).isoformat(),
                    })
                    logger.info(
                        f"[多空监控] {coin_id}: 资金费率={rate*100:.4f}% "
                        f"| 多空比≈{ls_ratio:.3f} "
                        f"| OI=${open_interest/1e6:.0f}M"
                    )
                    break  # 每个币种取第一个匹配的合约

            return results

        except Exception as e:
            logger.error(f"[多空监控] 采集失败: {e}")
            return []