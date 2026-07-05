"""
AlphaSentinel 任务调度器
核心调度逻辑，对应PRD第3-8章的所有定时任务
"""
import asyncio
from datetime import datetime, timezone, timedelta
from typing import Optional

import pandas as pd
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from apscheduler.triggers.cron import CronTrigger
from loguru import logger

from config.settings import settings
from storage.database import AsyncSessionLocal, check_db_connection
from storage.redis_client import redis_client
from storage.models import (
    MarketNews, PriceHistory, IndicatorsSnapshot,
    FundingRateHistory, Signal, PushLog, CrawlerStatus
)
from crawler.feixiaohao import FeixiaohaoNewsCrawler, FeixiaohaoPriceCrawler
from crawler.coinglass import (
    CoinglassCrawler, FearGreedCrawler,
    CoinGeckoDominanceCrawler, WhaleAlertCrawler,
    LiquidationMonitor, OnChainMonitor, ExchangeFlowMonitor
)
from crawler.binance_data import (
    BinanceKlinesCrawler, BinanceFundingCrawler, BinanceOpenInterestCrawler
)
from execution.live_trader import build_trader
from scanner.engine import MarketScanner
from indicators.calculator import IndicatorCalculator, ScoreBundle
from llm_engine.sentiment import (
    SentimentAnalyzer, ContradictionDetector,
    NarrativeDetector, DailyReportGenerator
)
from signal_engine.synthesizer import SignalSynthesizer, ExtremeValueMonitor
from push.notifier import push_manager

from sqlalchemy import select, and_, func
from sqlalchemy.dialects.postgresql import insert as pg_insert


class AlphaSentinelScheduler:
    """AlphaSentinel 主调度器"""

    def __init__(self):
        self.scheduler = AsyncIOScheduler(timezone="Asia/Shanghai")
        self.indicator_calc = IndicatorCalculator()
        self.signal_synth = SignalSynthesizer()
        self.extreme_monitor = ExtremeValueMonitor()
        self.sentiment_analyzer = SentimentAnalyzer()
        self.contradiction_detector = ContradictionDetector()
        self.narrative_detector = NarrativeDetector()
        self.daily_report_gen = DailyReportGenerator()

        # 内存状态缓存
        self._latest_prices: dict = {}
        self._latest_funding: dict = {}
        self._latest_oi: dict = {}
        self._market_state: dict = {}

        # V3.2 市场扫描器
        self.scanner = None
        if settings.scan_enabled:
            try:
                from llm_engine.sentiment import LLMClient
                from push.notifier import DingTalkPusher
                self.scanner = MarketScanner(
                    llm_client=LLMClient(),
                    pusher=DingTalkPusher() if settings.scan_push_enabled else None,
                )
                logger.info("📡 市场扫描器已启用(急涨/横盘突破/新币生命周期)")
            except Exception as e:
                logger.error(f"扫描器初始化失败: {e}")

        # V3.1 执行器（off=None / paper / live）
        self.trader = build_trader()
        self._current_execution_mode = settings.execution_mode
        if self.trader:
            logger.warning(f"⚙️ 执行模式: {settings.execution_mode}")

    async def start(self):
        """启动调度器"""
        logger.info("🚀 AlphaSentinel 调度器启动中...")

        # 初始化连接
        await self._init_connections()

        # V3.2.1: 建表+迁移(幂等)——不再依赖"API必须先启动"
        try:
            from storage.database import ensure_schema, ensure_default_strategy_config
            await ensure_schema()
            await ensure_default_strategy_config()
            logger.info("✅ 数据库表结构已确认")
        except Exception as e:
            logger.error(f"数据库结构初始化失败: {e}")

        # 注册定时任务
        self._register_jobs()

        # 启动调度器
        self.scheduler.start()
        logger.info("✅ 调度器启动成功，开始监控市场...")

        # 立即执行一次数据采集初始化
        await self._job_fetch_news()
        await self._job_fetch_market_data()
        # 立即采集情绪/基本面数据（不等1小时的定时器）
        await self._job_fetch_sentiment_data()
        # 立即采集资金费率（不等5分钟的定时器）
        await self._job_fetch_funding()
        # V3.1: 立即拉取真实K线（指标计算的数据基础）+ OI
        await self._job_fetch_klines()
        # V3.2: 启动即扫一轮
        if self.scanner:
            await self._job_scan_momentum()
        await self._job_fetch_oi()
        # 立即采集爆仓/多空比/链上数据
        await self._job_fetch_liquidation()
        await self._job_fetch_exchange_flow()
        await self._job_fetch_onchain()

        # 保持运行
        try:
            while True:
                await asyncio.sleep(10)
        except (KeyboardInterrupt, SystemExit):
            await self.stop()

    async def stop(self):
        """优雅关闭"""
        logger.info("调度器关闭中...")
        self.scheduler.shutdown(wait=True)
        await redis_client.disconnect()
        logger.info("✅ 调度器已关闭")

    async def _init_connections(self):
        """初始化数据库和Redis连接"""
        await check_db_connection()
        await redis_client.connect()

    def _register_jobs(self):
        """注册所有定时任务"""
        # ── 数据采集 ──────────────────────────────────────
        # 快讯采集：每30秒
        self.scheduler.add_job(
            self._job_fetch_news,
            IntervalTrigger(seconds=30),
            id="fetch_news",
            name="非小号快讯采集",
            max_instances=1,
            misfire_grace_time=10,
        )

        # 行情采集：每60秒
        self.scheduler.add_job(
            self._job_fetch_market_data,
            IntervalTrigger(seconds=60),
            id="fetch_market",
            name="行情数据采集",
            max_instances=1,
        )

        # V3.2 市场扫描
        if self.scanner:
            self.scheduler.add_job(self._job_scan_momentum, IntervalTrigger(minutes=5),
                id="scan_momentum", name="急涨急跌扫描", max_instances=1)
            self.scheduler.add_job(self._job_scan_breakout, IntervalTrigger(minutes=60),
                id="scan_breakout", name="横盘突破扫描", max_instances=1)
            self.scheduler.add_job(self._job_track_listings, IntervalTrigger(hours=6),
                id="track_listings", name="新币生命周期跟踪", max_instances=1)
            self.scheduler.add_job(self._job_verify_scans, IntervalTrigger(minutes=30),
                id="verify_scans", name="扫描警报事后验证", max_instances=1)

        # V3.1 真实K线（Binance现货）：每15分钟增量更新
        self.scheduler.add_job(
            self._job_fetch_klines,
            IntervalTrigger(minutes=15),
            id="fetch_klines",
            name="Binance真实K线采集",
            max_instances=1,
        )

        # V3.1 持仓量OI：每10分钟
        self.scheduler.add_job(
            self._job_fetch_oi,
            IntervalTrigger(minutes=10),
            id="fetch_oi",
            name="Binance持仓量采集",
            max_instances=1,
        )

        # V3.1 执行器行情驱动（止损止盈检查）：每2分钟
        self.scheduler.add_job(
            self._job_execution_tick,
            IntervalTrigger(minutes=2),
            id="execution_tick",
            name="执行器止损止盈检查",
            max_instances=1,
        )

        # 资金费率：每5分钟
        self.scheduler.add_job(
            self._job_fetch_funding,
            IntervalTrigger(minutes=5),
            id="fetch_funding",
            name="资金费率采集",
            max_instances=1,
        )

        # 恐惧贪婪指数：每小时
        self.scheduler.add_job(
            self._job_fetch_sentiment_data,
            IntervalTrigger(hours=1),
            id="fetch_fear_greed",
            name="恐惧贪婪指数采集",
            max_instances=1,
        )

        # 爆仓监控（Binance合约）：每5分钟
        self.scheduler.add_job(
            self._job_fetch_liquidation,
            IntervalTrigger(minutes=5),
            id="fetch_liquidation",
            name="爆仓数据监控",
            max_instances=1,
        )

        # 链上数据（blockchain.info）：每小时
        self.scheduler.add_job(
            self._job_fetch_onchain,
            IntervalTrigger(hours=1),
            id="fetch_onchain",
            name="链上数据监控",
            max_instances=1,
        )

        # 交易所流量/多空比（Binance合约）：每10分钟
        self.scheduler.add_job(
            self._job_fetch_exchange_flow,
            IntervalTrigger(minutes=10),
            id="fetch_whale",
            name="多空比监控",
            max_instances=1,
        )

        # ── 分析计算 ──────────────────────────────────────
        # 指标计算+信号合成：每2分钟
        self.scheduler.add_job(
            self._job_calculate_signals,
            IntervalTrigger(minutes=2),
            id="calculate_signals",
            name="指标计算+信号合成",
            max_instances=1,
        )

        # LLM情感打分：每5分钟（对未处理的新闻）
        self.scheduler.add_job(
            self._job_llm_sentiment,
            IntervalTrigger(minutes=5),
            id="llm_sentiment",
            name="LLM情感分析",
            max_instances=1,
        )

        # 叙事识别：每6小时
        self.scheduler.add_job(
            self._job_narrative_detection,
            IntervalTrigger(hours=6),
            id="narrative_detection",
            name="叙事热点识别",
            max_instances=1,
        )

        # ── 推送 ──────────────────────────────────────────
        # 每日早报：08:00
        self.scheduler.add_job(
            self._job_daily_report,
            CronTrigger(hour=8, minute=0),
            id="daily_report_morning",
            name="每日早报",
        )

        # 每日午报：16:00
        self.scheduler.add_job(
            self._job_daily_report,
            CronTrigger(hour=16, minute=0),
            id="daily_report_afternoon",
            name="每日午报",
        )

        # 每日夜报：00:00
        self.scheduler.add_job(
            self._job_daily_report,
            CronTrigger(hour=0, minute=0),
            id="daily_report_night",
            name="每日夜报",
        )

        # 信号事后验证：每30分钟检查未验证的信号
        self.scheduler.add_job(
            self._job_verify_signals,
            IntervalTrigger(minutes=30),
            id="verify_signals",
            name="信号事后验证",
            max_instances=1,
        )

        logger.info(f"✅ 已注册 {len(self.scheduler.get_jobs())} 个定时任务")

    # ════════════════════════════════════════════════════
    # 数据采集任务
    # ════════════════════════════════════════════════════
    async def _job_fetch_news(self):
        """快讯采集任务"""
        try:
            crawler = FeixiaohaoNewsCrawler()
            news_list = await crawler.run()

            if not news_list:
                return

            async with AsyncSessionLocal() as db:
                new_count = 0
                for item in news_list:
                    # 去重插入
                    existing = await db.execute(
                        select(MarketNews).where(MarketNews.news_id == item["news_id"])
                    )
                    if existing.scalar_one_or_none():
                        continue

                    from datetime import datetime
                    published_at = datetime.fromisoformat(item["published_at"])

                    news = MarketNews(
                        news_id=item["news_id"],
                        source=item["source"],
                        title=item["title"],
                        content=item.get("content", ""),
                        published_at=published_at,
                        tags=item.get("tags", []),
                        affected_coins=item.get("affected_coins", []),
                        platform_sentiment=item.get("platform_sentiment"),
                    )
                    db.add(news)
                    new_count += 1

                if new_count > 0:
                    await db.commit()
                    logger.info(f"📰 新增快讯 {new_count} 条")

            await self._update_crawler_status("feixiaohao_news", success=True)

        except Exception as e:
            logger.error(f"快讯采集任务失败: {e}")
            await self._update_crawler_status("feixiaohao_news", success=False, error=str(e))

    async def _job_fetch_market_data(self):
        """行情采集任务"""
        try:
            crawler = FeixiaohaoPriceCrawler()
            price_list = await crawler.run()

            async with AsyncSessionLocal() as db:
                for item in price_list:
                    from datetime import datetime
                    ts = datetime.fromisoformat(item["ts"])
                    price_record = PriceHistory(
                        coin_id=item["coin_id"],
                        ts=ts,
                        close=item["close"],
                        high=item.get("high"),
                        low=item.get("low"),
                        volume=item.get("volume"),
                        market_cap=item.get("market_cap"),
                        source=item.get("source", "coingecko"),
                    )
                    # 使用 upsert
                    from sqlalchemy.dialects.postgresql import insert
                    stmt = insert(PriceHistory).values(
                        coin_id=price_record.coin_id,
                        ts=price_record.ts,
                        close=price_record.close,
                        high=price_record.high,
                        low=price_record.low,
                        volume=price_record.volume,
                        market_cap=price_record.market_cap,
                        source=price_record.source,
                    ).on_conflict_do_update(
                        index_elements=["coin_id", "ts"],
                        set_={"close": price_record.close, "volume": price_record.volume},
                    )
                    await db.execute(stmt)

                    # 更新内存缓存
                    self._latest_prices[item["coin_id"]] = item

                await db.commit()

            logger.debug(f"📈 行情更新: {len(price_list)} 个币种")
            await self._update_crawler_status("feixiaohao_price", success=True)

        except Exception as e:
            logger.error(f"行情采集任务失败: {e}")
            await self._update_crawler_status("feixiaohao_price", success=False, error=str(e))

    async def _job_scan_momentum(self):
        """V3.2: 全市场急涨急跌扫描(单次ticker调用+限量深查)"""
        try:
            alerts = await self.scanner.scan_momentum()
            if alerts:
                logger.info(f"📡 急涨扫描: {len(alerts)} 个新警报")
            await self._update_crawler_status("market_scanner", success=True)
        except Exception as e:
            logger.error(f"急涨扫描失败: {e}")
            await self._update_crawler_status("market_scanner", success=False, error=str(e))

    async def _job_scan_breakout(self):
        """V3.2: 横盘突破扫描"""
        try:
            alerts = await self.scanner.scan_breakouts()
            if alerts:
                logger.info(f"📡 突破扫描: {len(alerts)} 个新警报")
            await self.scanner.expire_watchlist()
        except Exception as e:
            logger.error(f"突破扫描失败: {e}")

    async def _job_track_listings(self):
        """V3.2: 新币生命周期跟踪(洗盘回升假设)"""
        try:
            alerts = await self.scanner.track_listings()
            if alerts:
                logger.info(f"📡 新币跟踪: {len(alerts)} 个回升确认")
        except Exception as e:
            logger.error(f"新币跟踪失败: {e}")

    async def _job_verify_scans(self):
        """V3.2: 扫描警报事后验证(模式有效性统计)"""
        try:
            await self.scanner.verify_outcomes()
        except Exception as e:
            logger.error(f"扫描验证失败: {e}")

    async def _job_fetch_klines(self):
        """V3.1: 采集Binance真实OHLCV K线，供指标计算使用"""
        try:
            async with BinanceKlinesCrawler(limit=200) as crawler:
                rows = await crawler.fetch()

            saved = 0
            async with AsyncSessionLocal() as db:
                for item in rows:
                    if not item.get("is_closed", True):
                        continue  # 未收盘的K线不入库，避免指标抖动
                    ts = datetime.fromisoformat(item["ts"])
                    stmt = pg_insert(PriceHistory).values(
                        coin_id=item["coin_id"], ts=ts,
                        open=item["open"], high=item["high"], low=item["low"],
                        close=item["close"], volume=item["volume"],
                        volume_usd=item.get("volume_usd"),
                        source=item["source"],
                    ).on_conflict_do_update(
                        index_elements=["coin_id", "ts"],
                        set_={
                            "open": item["open"], "high": item["high"],
                            "low": item["low"], "close": item["close"],
                            "volume": item["volume"], "source": item["source"],
                        },
                    )
                    await db.execute(stmt)
                    saved += 1
                await db.commit()

            logger.info(f"🕯️ 真实K线更新: {saved} 根 ({settings.kline_interval})")
            await self._update_crawler_status("binance_klines", success=True)
        except Exception as e:
            logger.error(f"K线采集任务失败: {e}")
            await self._update_crawler_status("binance_klines", success=False, error=str(e))

    async def _job_fetch_oi(self):
        """V3.1: 采集持仓量及24h变化"""
        try:
            async with BinanceOpenInterestCrawler() as crawler:
                rows = await crawler.fetch()
            for item in rows:
                self._latest_oi[item["coin_id"]] = item
            await self._update_crawler_status("binance_oi", success=True)
        except Exception as e:
            logger.warning(f"OI采集失败: {e}")
            await self._update_crawler_status("binance_oi", success=False, error=str(e))

    async def _check_execution_mode_change(self):
        """检测界面/数据库里的执行模式是否变化，变化则安全重建 self.trader
        (PaperTrader/LiveTrader 的仓位状态持久化在磁盘/交易所，重建实例不丢仓位)"""
        from config.live_config import get_effective_config
        try:
            cfg = await get_effective_config()
        except Exception as e:
            logger.error(f"读取生效执行模式失败: {e}")
            return
        new_mode = cfg["execution_mode"]
        if new_mode == self._current_execution_mode:
            return
        logger.warning(f"⚙️ 执行模式变更: {self._current_execution_mode} → {new_mode}")
        self.trader = build_trader(mode=new_mode)
        self._current_execution_mode = new_mode

    async def _job_execution_tick(self):
        """V3.1: 用最新价驱动执行器的止损止盈检查"""
        await self._check_execution_mode_change()
        if not self.trader:
            return
        try:
            prices = {
                coin: float(p.get("close"))
                for coin, p in self._latest_prices.items()
                if p.get("close")
            }
            if prices:
                self.trader.on_price_tick(prices)
        except Exception as e:
            logger.error(f"执行器tick失败: {e}")

    async def _job_fetch_funding(self):
        """资金费率采集任务（V3.1: Binance为主源，CoinGecko兜底）"""
        try:
            funding_list = []
            try:
                async with BinanceFundingCrawler() as bc:
                    funding_list = await bc.fetch()
            except Exception as e:
                logger.warning(f"Binance资金费率失败，尝试备用源: {e}")
            if not funding_list:
                crawler = CoinglassCrawler()
                funding_list = await crawler.run()
                # 备用源无法保证质量，标记来源
                for item in funding_list:
                    item.setdefault("funding_rate_source",
                                    "estimated" if item.get("exchange") == "estimated" else "real")

            # V3.1: 每轮重置缓存（旧实现无限append，均值被陈旧数据污染）
            self._latest_funding = {}

            async with AsyncSessionLocal() as db:
                for item in funding_list:
                    from datetime import datetime
                    ts = datetime.fromisoformat(item["ts"])
                    record = FundingRateHistory(
                        coin_id=item["coin_id"],
                        exchange=item["exchange"],
                        rate=item["rate"],
                        ts=ts,
                    )
                    from sqlalchemy.dialects.postgresql import insert
                    stmt = insert(FundingRateHistory).values(
                        coin_id=record.coin_id,
                        exchange=record.exchange,
                        rate=record.rate,
                        ts=record.ts,
                    ).on_conflict_do_nothing()
                    await db.execute(stmt)

                    # 更新内存缓存（取平均费率）
                    coin = item["coin_id"]
                    if coin not in self._latest_funding:
                        self._latest_funding[coin] = []
                    self._latest_funding[coin].append(item["rate"])

                await db.commit()

            logger.debug(f"💰 资金费率更新: {len(funding_list)} 条")

            # 检查极端资金费率
            await self._check_extreme_funding()

            await self._update_crawler_status("coinglass_funding", success=True)

        except Exception as e:
            logger.error(f"资金费率采集失败: {e}")
            await self._update_crawler_status("coinglass_funding", success=False, error=str(e))

    async def _job_fetch_sentiment_data(self):
        """情绪数据采集（恐惧贪婪指数、BTC主导率）"""
        try:
            fg_crawler = FearGreedCrawler()
            fg_data = await fg_crawler.run()
            if fg_data:
                self._market_state["fear_greed"] = fg_data[0].get("value", 50)
                self._market_state["fear_classification"] = fg_data[0].get("classification", "Neutral")

            dom_crawler = CoinGeckoDominanceCrawler()
            dom_data = await dom_crawler.run()
            if dom_data:
                self._market_state["btc_dominance"] = dom_data[0].get("btc_dominance", 50)

            await redis_client.cache_market_state(self._market_state, ttl=3600)
            logger.debug(f"😨 情绪指数更新: 恐惧贪婪={self._market_state.get('fear_greed')}")
            await self._update_crawler_status("alternative_fear_greed", success=True)
            await self._update_crawler_status("coingecko_dominance", success=True)

        except Exception as e:
            logger.error(f"情绪数据采集失败: {e}")
            await self._update_crawler_status("alternative_fear_greed", success=False, error=str(e))

    async def _job_fetch_liquidation(self):
        """爆仓数据监控（Binance合约估算）"""
        try:
            crawler = LiquidationMonitor()
            data = await crawler.run()
            if data:
                liq = data[0]
                self._market_state["liquidation_1h_usd"] = liq.get("liquidation_1h_usd", 0)
                self._market_state["long_liq_1h"] = liq.get("long_liq_1h", 0)
                self._market_state["short_liq_1h"] = liq.get("short_liq_1h", 0)
            await self._update_crawler_status("coinglass_liquidation", success=True)
        except Exception as e:
            logger.error(f"爆仓监控失败: {e}")
            await self._update_crawler_status("coinglass_liquidation", success=False, error=str(e))

    async def _job_fetch_onchain(self):
        """链上数据采集（blockchain.info）"""
        try:
            crawler = OnChainMonitor()
            data = await crawler.run()
            if data:
                chain = data[0]
                self._market_state["btc_tx_count_24h"] = chain.get("btc_tx_count_24h")
                self._market_state["btc_mempool_size"] = chain.get("btc_mempool_size")
                self._market_state["btc_hash_rate"] = chain.get("btc_hash_rate")
            await self._update_crawler_status("glassnode", success=True)
        except Exception as e:
            logger.error(f"链上数据采集失败: {e}")
            await self._update_crawler_status("glassnode", success=False, error=str(e))

    async def _job_fetch_exchange_flow(self):
        """交易所流量监控（Binance多空比）"""
        try:
            crawler = ExchangeFlowMonitor()
            data = await crawler.run()
            if data:
                for item in data:
                    coin = item.get("symbol", "BTC")
                    self._market_state[f"ls_ratio_{coin}"] = item.get("global_ls_ratio", 1.0)
                    self._market_state[f"top_ls_{coin}"] = item.get("top_account_ls", 1.0)
                    self._market_state[f"big_money_bearish_{coin}"] = item.get("is_big_money_bearish", False)
            await self._update_crawler_status("whale_alert", success=True)
        except Exception as e:
            logger.error(f"交易所流量监控失败: {e}")
            await self._update_crawler_status("whale_alert", success=False, error=str(e))

    async def _job_fetch_whale_alerts(self):
        """鲸鱼转账监控（已替换为交易所流量监控）"""
        await self._job_fetch_exchange_flow()

    async def _job_fetch_whale_alerts_legacy(self):
        """原始 Whale Alert API（需要付费Key）"""
        try:
            crawler = WhaleAlertCrawler()
            whale_data = await crawler.run()

            if not whale_data:
                return

            for tx in whale_data:
                symbol = tx.get("symbol", "")
                amount_usd = tx.get("amount_usd", 0)
                is_exchange_inflow = tx.get("is_exchange_inflow", False)

                # 转入交易所超过阈值 → 推送L1预警
                if is_exchange_inflow and symbol == "BTC":
                    amount_btc = tx.get("amount", 0)
                    if amount_btc >= settings.whale_alert_threshold_btc:
                        from signal_engine.synthesizer import TradeSignal
                        alert = TradeSignal(
                            coin_id="BTC",
                            signal_type="SELL",
                            level="L1",
                            composite_score=72.0,
                            score_technical=50.0,
                            score_funding=70.0,
                            score_sentiment=60.0,
                            score_fundamental=80.0,
                            trigger_indicators={"whale_btc_inflow": amount_btc},
                            llm_reason=f"链上监测：{amount_btc:.0f} BTC转入交易所（约${amount_usd/1e6:.1f}M），潜在抛压",
                            llm_confidence=0.80,
                            contradiction_detected=False,
                            price_at_signal=self._latest_prices.get("BTC", {}).get("close"),
                        )
                        await push_manager.push_signal(alert, channels=["dingtalk"])
                        logger.warning(f"🐋 鲸鱼预警推送: BTC {amount_btc:.0f}枚转入交易所")

        except Exception as e:
            logger.error(f"鲸鱼监控失败: {e}")

    # ════════════════════════════════════════════════════
    # 分析计算任务
    # ════════════════════════════════════════════════════
    async def _job_calculate_signals(self):
        """指标计算 + 信号合成（核心任务）"""
        # V3.2.2: 默认币种 + 手动监控的币种一起处理
        coins = await self._get_all_monitored_coins()
        for coin_id in coins:
            try:
                await self._process_coin(coin_id)
            except Exception as e:
                logger.error(f"[{coin_id}] 信号计算失败: {e}")

    async def _get_all_monitored_coins(self) -> list:
        """界面设置的核心监控币种 + 手动添加/扫描命中的活跃监控币,并注入到采集器"""
        from crawler.binance_data import set_dynamic_coins, set_core_coins, get_active_coins
        from config.live_config import get_effective_config
        try:
            cfg = await get_effective_config()
            set_core_coins(cfg["watched_coins"])
        except Exception as e:
            logger.debug(f"读取核心监控币种失败: {e}")
        dynamic = []
        try:
            from storage.models import WatchlistCoin
            from sqlalchemy import select as _select
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(
                    _select(WatchlistCoin.coin_id).where(WatchlistCoin.active == True)
                )).all()
            dynamic = [r[0] for r in rows]
        except Exception as e:
            logger.debug(f"读取监控池失败: {e}")
        set_dynamic_coins(dynamic)
        return get_active_coins()

    async def _process_coin(self, coin_id: str):
        """处理单个币种的指标计算和信号合成"""
        # 1. 获取价格历史数据
        df = await self._get_price_df(coin_id, limit=200)
        if df is None or len(df) < 14:
            logger.debug(f"[{coin_id}] 价格数据不足14条，跳过（当前{len(df) if df is not None else 0}条）")
            return
        # 数据不足时给出提示
        if len(df) < 30:
            logger.debug(f"[{coin_id}] 价格数据{len(df)}条，部分技术指标可能不准确（建议30条+）")

        current_price = float(df["close"].iloc[-1])

        # 2. 计算技术指标
        from indicators.calculator import TechnicalIndicators
        tech_indicators = TechnicalIndicators.calculate(df)
        tech_indicators["current_price"] = current_price

        # 3. 获取资金面数据（V3.1: 拿不到就传None让该子项退出评分，不再用0冒充）
        funding_rates = self._latest_funding.get(coin_id, [])
        avg_funding = sum(funding_rates) / len(funding_rates) if funding_rates else None
        oi_info = self._latest_oi.get(coin_id, {})
        funding_data = {
            "funding_rate": avg_funding,
            "funding_rate_source": "real" if funding_rates else "estimated",
            "oi_change_pct": oi_info.get("oi_change_pct"),
            "liquidation_1h_usd": self._market_state.get("liquidation_1h_usd"),
            "liquidation_source": "real" if "liquidation_1h_usd" in self._market_state else "placeholder",
        }

        # 4. 获取情绪面数据（V3.1: 移除RSI反填FGI的循环论证）
        llm_news_count = self._market_state.get(f"llm_news_count_{coin_id}", 0)
        sentiment_data = {
            "fear_greed_index": self._market_state.get("fear_greed"),
            "fear_greed_source": "real" if "fear_greed" in self._market_state else "derived",
            "llm_sentiment_avg": self._market_state.get(f"llm_avg_{coin_id}"),
            "llm_news_count": llm_news_count,
            "narrative_heat": self._market_state.get("narrative_heat"),
            "narrative_source": "real" if "narrative_heat" in self._market_state else "default",
            "llm_confidence": self._market_state.get(f"llm_confidence_{coin_id}", 0.8),
        }

        # 5. 获取基本面数据
        fundamental_data = {
            "btc_dominance_change_7d": self._market_state.get("btc_dominance_change_7d"),
            "nvt_ratio": self._market_state.get("nvt_ratio"),
            "mvrv_ratio": self._market_state.get("mvrv_ratio"),
            "whale_exchange_inflow_btc": self._market_state.get("whale_exchange_inflow_btc"),
        }

        # 6. 合成综合评分（缺失维度由calculator自动做权重归一化）

        score_bundle = self.indicator_calc.calculate_composite_score(
            tech_indicators, funding_data, sentiment_data, fundamental_data, current_price
        )

        # 7. 矛盾检测 - 触发LLM（仅当背离显著时）
        if score_bundle.contradiction_detected:
            contradiction_result = await self.contradiction_detector.detect(
                coin_id=coin_id,
                price=current_price,
                tech_score=score_bundle.technical,
                sentiment_score=score_bundle.sentiment,
                indicators=tech_indicators,
                sentiment_data=sentiment_data,
            )
            if contradiction_result.get("contradiction"):
                await push_manager.push_contradiction_alert(
                    coin_id, score_bundle.technical,
                    score_bundle.sentiment, contradiction_result
                )

        # 8. 信号合成
        signal = await self.signal_synth.synthesize(
            coin_id=coin_id,
            score_bundle=score_bundle,
            current_price=current_price,
            llm_reason=self._market_state.get(f"llm_reason_{coin_id}", ""),
        )

        # 9. 保存指标快照
        await self._save_indicators(coin_id, current_price, tech_indicators, score_bundle)

        # 10. 推送信号
        if signal:
            await self._save_and_push_signal(signal)

    async def _job_llm_sentiment(self):
        """LLM情感打分（处理未分析的新闻）"""
        try:
            async with AsyncSessionLocal() as db:
                # 获取最近30条未处理的新闻
                result = await db.execute(
                    select(MarketNews)
                    .where(MarketNews.llm_processed_at.is_(None))
                    .order_by(MarketNews.published_at.desc())
                    .limit(10)
                )
                unprocessed = result.scalars().all()

            if not unprocessed:
                return

            logger.info(f"🤖 开始LLM分析，{len(unprocessed)} 条新闻待处理")

            market_ctx = {
                "btc_price": self._latest_prices.get("BTC", {}).get("close", 0),
                "funding_rate": self._latest_funding.get("BTC", [0])[0] if self._latest_funding.get("BTC") else 0,
                "fear_greed": self._market_state.get("fear_greed", 50),
            }

            # 累计情感分（用于更新市场状态）
            sentiment_scores = []

            async with AsyncSessionLocal() as db:
                for news in unprocessed:
                    text = f"{news.title}\n{news.content or ''}"
                    result = await self.sentiment_analyzer.analyze_news(text, market_ctx)

                    # 更新数据库
                    news_obj = await db.get(MarketNews, news.id)
                    if news_obj:
                        news_obj.llm_sentiment_short = result.get("short_sentiment")
                        news_obj.llm_sentiment_mid = result.get("mid_sentiment")
                        news_obj.llm_confidence = result.get("confidence")
                        news_obj.llm_narrative_tag = result.get("narrative_tag")
                        news_obj.llm_reason = result.get("reason")
                        news_obj.llm_processed_at = datetime.now(timezone.utc)
                        db.add(news_obj)

                    # 累计情感分
                    if result.get("confidence", 0) >= 0.6:
                        sentiment_scores.append(result.get("short_sentiment", 0))

                    # 检查极端情感信号（单条新闻绝对值>8触发L1）
                    short_sent = abs(result.get("short_sentiment", 0))
                    if short_sent >= settings.llm_sentiment_alert_threshold:
                        await self._push_news_alert(news, result)

                await db.commit()

            # 更新市场情感均分
            if sentiment_scores:
                avg = sum(sentiment_scores) / len(sentiment_scores)
                self._market_state["llm_avg_BTC"] = avg
                logger.info(f"🤖 LLM情感均分: {avg:.2f}")

        except Exception as e:
            logger.error(f"LLM情感分析任务失败: {e}")

    async def _job_narrative_detection(self):
        """叙事热点识别（每6小时）"""
        try:
            async with AsyncSessionLocal() as db:
                six_hours_ago = datetime.now(timezone.utc) - timedelta(hours=6)
                result = await db.execute(
                    select(MarketNews)
                    .where(MarketNews.published_at >= six_hours_ago)
                    .order_by(MarketNews.published_at.desc())
                    .limit(100)
                )
                recent_news = result.scalars().all()

            news_list = [
                {"title": n.title, "published_at": str(n.published_at)}
                for n in recent_news
            ]

            result = await self.narrative_detector.detect(news_list)

            if result:
                # 更新市场状态
                hot = result.get("hot_narratives", [])
                max_heat = max((n.get("heat", 0) for n in hot), default=5)
                self._market_state["narrative_heat"] = max_heat
                self._market_state["narrative_data"] = result
                logger.info(f"🔥 叙事热点识别完成: {[n.get('tag') for n in hot[:3]]}")

        except Exception as e:
            logger.error(f"叙事识别任务失败: {e}")

    async def _job_daily_report(self):
        """每日综合研判报告"""
        try:
            # 准备报告数据
            report_data = {
                "fear_greed": self._market_state.get("fear_greed", 50),
                "fear_classification": self._market_state.get("fear_classification", "Neutral"),
                "avg_funding_rate": self._latest_funding.get("BTC", [0])[-1] * 100
                    if self._latest_funding.get("BTC") else 0,
                "liquidation_1h": self._market_state.get("liquidation_1h_usd", 0),
                "score_trend": "数据采集中...",
                "coin_performance": self._format_coin_performance(),
                "top_news": await self._get_recent_top_news(),
                "etf_flow": "N/A（需接入专用数据源）",
            }

            report = await self.daily_report_gen.generate(report_data)
            results = await push_manager.push_daily_report(report)
            logger.info(f"📊 每日报告已推送: {results}")

        except Exception as e:
            logger.error(f"每日报告任务失败: {e}")

    # ════════════════════════════════════════════════════
    # 辅助方法
    # ════════════════════════════════════════════════════
    async def _get_price_df(self, coin_id: str, limit: int = 200) -> Optional[pd.DataFrame]:
        """从数据库获取价格历史，返回DataFrame"""
        try:
            async with AsyncSessionLocal() as db:
                # V3.1: 优先使用Binance真实K线；没有时才降级到旧的价格快照
                kline_source = f"binance_{settings.kline_interval}"
                result = await db.execute(
                    select(PriceHistory)
                    .where(
                        PriceHistory.coin_id == coin_id,
                        PriceHistory.source == kline_source,
                    )
                    .order_by(PriceHistory.ts.desc())
                    .limit(limit)
                )
                rows = result.scalars().all()

                if len(rows) < 30:
                    logger.debug(f"[{coin_id}] 真实K线不足({len(rows)})，降级使用价格快照")
                    result = await db.execute(
                        select(PriceHistory)
                        .where(PriceHistory.coin_id == coin_id)
                        .order_by(PriceHistory.ts.desc())
                        .limit(limit)
                    )
                    rows = result.scalars().all()

            if not rows:
                return None

            df = pd.DataFrame([{
                "ts": r.ts,
                "open": float(r.open or r.close),
                "high": float(r.high or r.close),
                "low": float(r.low or r.close),
                "close": float(r.close),
                "volume": float(r.volume or 0),
            } for r in reversed(rows)])

            df.set_index("ts", inplace=True)
            return df

        except Exception as e:
            logger.error(f"[{coin_id}] 获取价格历史失败: {e}")
            return None


    async def _job_verify_signals(self):
        """信号事后验证：检查发出信号后4/8/24小时的价格变化"""
        try:
            from datetime import timedelta
            now = datetime.now(timezone.utc)

            async with AsyncSessionLocal() as db:
                # 获取未完全验证的信号（最近3天内）
                three_days_ago = now - timedelta(days=3)
                result = await db.execute(
                    select(Signal)
                    .where(
                        Signal.created_at >= three_days_ago,
                        Signal.price_at_signal.isnot(None),
                        # 还没完成24h验证的信号
                        Signal.outcome_24h_pct.is_(None),
                    )
                    .order_by(Signal.created_at.asc())
                    .limit(50)
                )
                signals = result.scalars().all()

            if not signals:
                return

            verified_count = 0
            async with AsyncSessionLocal() as db:
                for sig in signals:
                    entry_price = float(sig.price_at_signal)
                    sig_time = sig.created_at
                    coin_id = sig.coin_id

                    # 获取信号发出后各时间点的价格
                    updates = {}
                    for hours, field_name in [(4, "outcome_4h_pct"), (8, "outcome_8h_pct"), (24, "outcome_24h_pct")]:
                        target_time = sig_time + timedelta(hours=hours)
                        if target_time > now:
                            continue  # 时间还没到

                        # 找最近的价格记录
                        price_result = await db.execute(
                            select(PriceHistory.close)
                            .where(
                                PriceHistory.coin_id == coin_id,
                                PriceHistory.ts >= target_time - timedelta(minutes=5),
                                PriceHistory.ts <= target_time + timedelta(minutes=30),
                            )
                            .order_by(func.abs(
                                func.extract('epoch', PriceHistory.ts) - func.extract('epoch', target_time)
                            ))
                            .limit(1)
                        )
                        price_row = price_result.scalar_one_or_none()
                        if price_row:
                            pct = (float(price_row) - entry_price) / entry_price * 100
                            updates[field_name] = round(pct, 3)

                    if not updates:
                        continue

                    # V3.1 胜负定义：按推送的SL/TP模拟持仓路径 + 扣除假设成本。
                    # 旧定义（24h方向对=赢）会把「先打止损后反弹」记为赢，系统性高估胜率。
                    if "outcome_24h_pct" in updates:
                        is_buy = "BUY" in sig.signal_type
                        cost_pct = settings.assumed_roundtrip_cost_pct

                        # 取信号后24h的价格路径，逐条检查SL/TP触发
                        path_result = await db.execute(
                            select(PriceHistory.ts, PriceHistory.high, PriceHistory.low, PriceHistory.close)
                            .where(
                                PriceHistory.coin_id == coin_id,
                                PriceHistory.ts > sig_time,
                                PriceHistory.ts <= sig_time + timedelta(hours=24),
                            )
                            .order_by(PriceHistory.ts.asc())
                        )
                        path = path_result.all()

                        sl = float(sig.stop_loss_suggestion) if sig.stop_loss_suggestion else None
                        tp = float(sig.take_profit_suggestion) if sig.take_profit_suggestion else None
                        realized_pct = None
                        for row in path:
                            hi = float(row.high or row.close)
                            lo = float(row.low or row.close)
                            if is_buy:
                                if sl and lo <= sl:            # 保守：先查止损
                                    realized_pct = (sl - entry_price) / entry_price * 100
                                    break
                                if tp and hi >= tp:
                                    realized_pct = (tp - entry_price) / entry_price * 100
                                    break
                            else:
                                if sl and hi >= sl:
                                    realized_pct = (entry_price - sl) / entry_price * 100
                                    break
                                if tp and lo <= tp:
                                    realized_pct = (entry_price - tp) / entry_price * 100
                                    break
                        if realized_pct is None:
                            # 24h内未触发SL/TP：按24h收盘方向结算
                            raw = updates["outcome_24h_pct"]
                            realized_pct = raw if is_buy else -raw

                        updates["is_win"] = (realized_pct - cost_pct) > 0
                        updates["verified_at"] = now

                    # 更新信号记录
                    sig_obj = await db.get(Signal, sig.id)
                    if sig_obj:
                        for k, v in updates.items():
                            setattr(sig_obj, k, v)
                        db.add(sig_obj)
                        verified_count += 1

                if verified_count > 0:
                    await db.commit()
                    logger.info(f"📊 信号验证完成: {verified_count} 条信号已更新验证结果")

        except Exception as e:
            logger.error(f"信号验证任务失败: {e}")

    async def _save_indicators(self, coin_id: str, price: float, tech: dict, bundle: ScoreBundle):
        """保存指标快照"""
        try:
            async with AsyncSessionLocal() as db:
                snap = IndicatorsSnapshot(
                    coin_id=coin_id,
                    ts=datetime.now(timezone.utc),
                    rsi_14=tech.get("rsi_14"),
                    macd_dif=tech.get("macd_dif"),
                    macd_dea=tech.get("macd_dea"),
                    macd_histogram=tech.get("macd_histogram"),
                    bb_upper=tech.get("bb_upper"),
                    bb_mid=tech.get("bb_mid"),
                    bb_lower=tech.get("bb_lower"),
                    bb_width=tech.get("bb_width"),
                    bb_position=tech.get("bb_position"),
                    ma_5=tech.get("ma_5"),
                    ma_20=tech.get("ma_20"),
                    ma_60=tech.get("ma_60"),
                    volume_ratio=tech.get("volume_ratio"),
                    regime=bundle.regime,
                    funding_rate=bundle.raw.get("funding_rate"),
                    fear_greed_index=bundle.raw.get("fear_greed_index"),
                    btc_dominance=bundle.raw.get("btc_dominance"),
                    score_technical=bundle.technical,
                    score_funding=bundle.funding,
                    score_sentiment=bundle.sentiment,
                    score_fundamental=bundle.fundamental,
                    composite_score=bundle.composite,
                    contradiction_detected=bundle.contradiction_detected,
                    contradiction_severity=bundle.contradiction_severity,
                )
                db.add(snap)
                await db.commit()
        except Exception as e:
            logger.debug(f"[{coin_id}] 指标保存失败（可能重复）: {e}")

    async def _save_and_push_signal(self, signal):
        """保存信号并推送"""
        try:
            async with AsyncSessionLocal() as db:
                signal_record = Signal(
                    coin_id=signal.coin_id,
                    signal_type=signal.signal_type,
                    level=signal.level,
                    composite_score=signal.composite_score,
                    score_technical=signal.score_technical,
                    score_funding=signal.score_funding,
                    score_sentiment=signal.score_sentiment,
                    score_fundamental=signal.score_fundamental,
                    trigger_indicators=signal.trigger_indicators,
                    llm_reason=signal.llm_reason,
                    llm_confidence=signal.llm_confidence,
                    contradiction_detected=signal.contradiction_detected,
                    price_at_signal=signal.price_at_signal,
                    stop_loss_suggestion=signal.stop_loss_suggestion,
                    take_profit_suggestion=signal.take_profit_suggestion,
                    position_suggestion_pct=signal.position_suggestion_pct,
                )
                db.add(signal_record)
                await db.flush()

                # 推送
                push_results = await push_manager.push_signal(signal)
                signal_record.is_sent = any(push_results.values())
                signal_record.sent_at = datetime.now(timezone.utc)

                # 记录推送日志
                for channel, success in push_results.items():
                    log = PushLog(
                        signal_id=signal_record.id,
                        channel=channel,
                        status="sent" if success else "failed",
                    )
                    db.add(log)

                await db.commit()
                logger.info(f"💾 信号已保存并推送: {signal.coin_id} {signal.signal_type}")

            # V3.1: 路由到执行器（paper/live；LLM与评分永远不直接下单，
            # 所有单都经过 RiskManager）
            if self.trader:
                try:
                    self.trader.on_signal(signal)
                except Exception as e:
                    logger.error(f"执行器处理信号失败: {e}")

        except Exception as e:
            logger.error(f"信号保存推送失败: {e}")

    async def _check_extreme_funding(self):
        """检查极端资金费率"""
        for coin_id, rates in self._latest_funding.items():
            if not rates:
                continue
            avg_rate = sum(rates) / len(rates)
            current_price = self._latest_prices.get(coin_id, {}).get("close", 0)

            signal = await self.extreme_monitor.check_extreme_funding_rate(
                coin_id, avg_rate, current_price
            )
            if signal:
                await self._save_and_push_signal(signal)

    async def _push_news_alert(self, news, llm_result: dict):
        """推送重要新闻LLM预警"""
        from signal_engine.synthesizer import TradeSignal
        sentiment = llm_result.get("short_sentiment", 0)
        signal_type = "BUY" if sentiment > 0 else "SELL"

        alert = TradeSignal(
            coin_id=",".join(llm_result.get("affected_coins", ["MARKET"])[:2]),
            signal_type=signal_type,
            level="L1",
            composite_score=20.0 if sentiment > 0 else 80.0,
            score_technical=50.0,
            score_funding=50.0,
            score_sentiment=10.0 if sentiment > 0 else 90.0,
            score_fundamental=50.0,
            trigger_indicators={"news_title": news.title, "llm_sentiment": sentiment},
            llm_reason=f"📰 重大新闻：{news.title[:60]}... | {llm_result.get('reason', '')}",
            llm_confidence=llm_result.get("confidence", 0.7),
            contradiction_detected=False,
        )
        await push_manager.push_signal(alert, channels=["dingtalk"])

    async def _update_crawler_status(self, source: str, success: bool, error: str = None):
        """更新爬虫状态到数据库（自动创建不存在的记录）"""
        try:
            async with AsyncSessionLocal() as db:
                result = await db.execute(
                    select(CrawlerStatus).where(CrawlerStatus.source == source)
                )
                status_obj = result.scalar_one_or_none()
                if not status_obj:
                    # 记录不存在则自动创建
                    status_obj = CrawlerStatus(source=source, status="active", error_count=0)
                    db.add(status_obj)
                    await db.flush()  # 获取id

                if success:
                    status_obj.last_success = datetime.now(timezone.utc)
                    status_obj.error_count = 0
                    status_obj.status = "active"
                    status_obj.error_msg = None
                else:
                    status_obj.last_error = datetime.now(timezone.utc)
                    status_obj.error_count = (status_obj.error_count or 0) + 1
                    status_obj.error_msg = error
                    if (status_obj.error_count or 0) >= 5:
                        status_obj.status = "failed"
                    elif (status_obj.error_count or 0) >= 3:
                        status_obj.status = "degraded"

                db.add(status_obj)
                await db.commit()
        except Exception as e:
            logger.debug(f"crawler_status 更新失败({source}): {e}")

    def _format_coin_performance(self) -> str:
        """格式化币种表现摘要"""
        lines = []
        for coin_id, data in list(self._latest_prices.items())[:5]:
            change = data.get("price_change_24h_pct")
            price = data.get("close", 0)
            change_str = f"+{change:.2f}%" if change and change > 0 else f"{change:.2f}%" if change else "N/A"
            lines.append(f"{coin_id}: ${price:,.2f} ({change_str})")
        return "\n".join(lines) if lines else "数据采集中..."

    async def _get_recent_top_news(self) -> str:
        """获取最近重要新闻摘要"""
        try:
            async with AsyncSessionLocal() as db:
                three_hours_ago = datetime.now(timezone.utc) - timedelta(hours=3)
                result = await db.execute(
                    select(MarketNews)
                    .where(and_(
                        MarketNews.published_at >= three_hours_ago,
                        MarketNews.llm_sentiment_short.isnot(None)
                    ))
                    .order_by(func.abs(MarketNews.llm_sentiment_short).desc())
                    .limit(5)
                )
                news_list = result.scalars().all()

            return "\n".join([
                f"• {n.title[:60]}... (情感:{n.llm_sentiment_short:+.0f})"
                for n in news_list
            ]) or "暂无重要快讯"
        except Exception:
            return "数据获取中..."


async def main():
    """调度器入口"""
    logger.add(
        "logs/alphasentinel_{time}.log",
        rotation="1 day",
        retention="30 days",
        level=settings.log_level,
        encoding="utf-8",
    )
    logger.info("=" * 60)
    logger.info("🪙 AlphaSentinel 阿尔法哨兵 启动")
    logger.info("=" * 60)

    scheduler = AlphaSentinelScheduler()
    await scheduler.start()


if __name__ == "__main__":
    asyncio.run(main())