"""
市场扫描引擎（V3.2）
职责:全市场取数 → 跑探测器 → 去重冷却 → AI消息面归因 → 入库/入监控池/推送 → 事后验证。

API 成本控制(Binance公开端点,weight制):
- 24hr ticker 全市场一次调用(weight 80),急涨扫描每5分钟只用这一个请求
- K线请求只对入围候选发起,每轮有上限
"""
from datetime import datetime, timezone, timedelta
from typing import Optional
import pandas as pd
from loguru import logger
from sqlalchemy import select, update as sa_update

from config.settings import settings
from crawler.base import BaseCrawler
from scanner.detectors import (
    ScanHit, is_scannable_symbol,
    detect_consolidation_breakout, detect_momentum_spike, analyze_new_listing,
)
from storage.database import AsyncSessionLocal
from storage.models import ScanAlert, WatchlistCoin, MarketNews

SPOT_BASE = "https://api.binance.com"


class _MarketFetcher(BaseCrawler):
    source_name = "market_scanner"

    async def fetch(self):  # pragma: no cover
        return []

    async def all_tickers(self) -> list[dict]:
        """全市场 24hr ticker,一次调用"""
        data = await self._fetch(f"{SPOT_BASE}/api/v3/ticker/24hr")
        return data if isinstance(data, list) else []

    async def klines(self, symbol: str, interval: str, limit: int = 60,
                     start_ms: Optional[int] = None) -> Optional[pd.DataFrame]:
        params = {"symbol": symbol, "interval": interval, "limit": limit}
        if start_ms is not None:
            params["startTime"] = start_ms
        data = await self._fetch(f"{SPOT_BASE}/api/v3/klines", params=params)
        if not isinstance(data, list) or not data:
            return None
        rows = [{
            "ts": datetime.fromtimestamp(k[0] / 1000, tz=timezone.utc),
            "open": float(k[1]), "high": float(k[2]), "low": float(k[3]),
            "close": float(k[4]), "volume": float(k[5]), "quote_volume": float(k[7]),
        } for k in data]
        return pd.DataFrame(rows).set_index("ts")

    async def first_kline_time(self, symbol: str) -> Optional[datetime]:
        """交易对第一根日K的时间 ≈ 上市时间"""
        df = await self.klines(symbol, "1d", limit=1, start_ms=0)
        return df.index[0].to_pydatetime() if df is not None and len(df) else None


class MarketScanner:
    def __init__(self, llm_client=None, pusher=None):
        self.llm = llm_client
        self.pusher = pusher

    # ═══════════ 急涨/急跌扫描(每5分钟,轻量)═══════════
    async def scan_momentum(self) -> list[ScanAlert]:
        alerts = []
        async with _MarketFetcher() as mf:
            tickers = await mf.all_tickers()
            candidates = []
            for t in tickers:
                sym = t.get("symbol", "")
                if not is_scannable_symbol(sym):
                    continue
                try:
                    chg = float(t["priceChangePercent"])
                    qv = float(t["quoteVolume"])
                    price = float(t["lastPrice"])
                except (KeyError, ValueError):
                    continue
                if qv >= settings.scan_min_volume_usd and abs(chg) >= settings.scan_spike_24h_pct:
                    candidates.append((sym, chg, qv, price))

            # 按异动幅度排序,限流:每轮最多深查 N 个
            candidates.sort(key=lambda x: -abs(x[1]))
            for sym, chg, qv, price in candidates[: settings.scan_max_deep_checks]:
                if await self._in_cooldown(sym, ("spike_up", "spike_down")):
                    continue
                df_1h = await mf.klines(sym, "1h", limit=30)
                hit = detect_momentum_spike(
                    sym, chg, qv, df_1h,
                    spike_24h_pct=settings.scan_spike_24h_pct,
                    spike_1h_pct=settings.scan_spike_1h_pct,
                    min_volume_usd=settings.scan_min_volume_usd,
                )
                if hit and hit.score >= settings.scan_min_score:
                    hit.price = price
                    alerts.append(await self._register_hit(hit))
        return [a for a in alerts if a]

    # ═══════════ 横盘突破扫描(每小时)═══════════
    async def scan_breakouts(self) -> list[ScanAlert]:
        alerts = []
        async with _MarketFetcher() as mf:
            tickers = await mf.all_tickers()
            # 入围:量够 + 当日已有正向动作(3%~急涨阈值之间也扫,突破往往先于暴涨)
            shortlist = []
            for t in tickers:
                sym = t.get("symbol", "")
                if not is_scannable_symbol(sym):
                    continue
                try:
                    chg = float(t["priceChangePercent"])
                    qv = float(t["quoteVolume"])
                    price = float(t["lastPrice"])
                except (KeyError, ValueError):
                    continue
                if qv >= settings.scan_min_volume_usd and chg >= settings.scan_breakout_prefilter_pct:
                    shortlist.append((sym, chg, price, qv))
            shortlist.sort(key=lambda x: -x[3])

            for sym, chg, price, qv in shortlist[: settings.scan_max_breakout_checks]:
                if await self._in_cooldown(sym, ("breakout",), hours=48):
                    continue
                df_d = await mf.klines(sym, "1d", limit=70)
                hit = detect_consolidation_breakout(
                    df_d, sym,
                    band_max=settings.scan_band_max,
                    vol_mult_min=settings.scan_breakout_vol_mult,
                )
                if hit and hit.score >= settings.scan_min_score:
                    hit.change_24h_pct = chg
                    alerts.append(await self._register_hit(hit))
        return [a for a in alerts if a]

    # ═══════════ 新币生命周期跟踪(每6小时)═══════════
    async def track_listings(self) -> list[ScanAlert]:
        alerts = []
        now = datetime.now(timezone.utc)
        async with _MarketFetcher() as mf:
            tickers = await mf.all_tickers()
            symbols = [t["symbol"] for t in tickers
                       if is_scannable_symbol(t.get("symbol", ""))
                       and float(t.get("quoteVolume", 0) or 0) >= settings.scan_listing_min_volume_usd]

            async with AsyncSessionLocal() as db:
                known = {r.symbol for r in (await db.execute(select(WatchlistCoin.symbol))).all()}

            # 发现新交易对:查第一根K线时间,限每轮 N 个避免打满限速
            unknown = [s for s in symbols if s not in known][: settings.scan_listing_discover_per_run]
            for sym in unknown:
                try:
                    listed = await mf.first_kline_time(sym)
                except Exception:
                    continue
                if not listed:
                    continue
                age = (now - listed).days
                if age > settings.scan_listing_track_days:
                    # 老币:登记为已知但不激活跟踪
                    await self._upsert_watchlist(sym, reason="known_old", listed_at=listed,
                                                 active=False, phase="mature")
                    continue
                await self._upsert_watchlist(sym, reason="new_listing", listed_at=listed,
                                             active=True, phase="initial",
                                             ttl_days=settings.scan_listing_track_days)
                logger.info(f"[扫描] 发现新币 {sym},上市 {age} 天,纳入生命周期跟踪")

            # 更新在跟踪的新币阶段 + 检查洗盘回升
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(
                    select(WatchlistCoin).where(
                        WatchlistCoin.active == True,
                        WatchlistCoin.reason == "new_listing",
                    )
                )).scalars().all()

            for wc in rows:
                df_d = await mf.klines(wc.symbol, "1d", limit=90)
                if df_d is None:
                    continue
                info = analyze_new_listing(
                    df_d, wc.symbol, wc.listed_at, now,
                    washout_min_days=settings.scan_washout_min_days,
                    washout_max_days=settings.scan_washout_max_days,
                    min_drawdown_pct=settings.scan_washout_min_drawdown_pct,
                )
                async with AsyncSessionLocal() as db:
                    await db.execute(sa_update(WatchlistCoin).where(WatchlistCoin.id == wc.id).values(
                        lifecycle_phase=info["phase"],
                        listing_high=info.get("listing_high"),
                        listing_low_after_high=info.get("low_after_high"),
                        active=info["age_days"] <= settings.scan_listing_track_days,
                    ))
                    await db.commit()
                if info.get("hit") and not await self._in_cooldown(wc.symbol, ("listing_recovery",), hours=72):
                    a = await self._register_hit(info["hit"])
                    if a:
                        alerts.append(a)
        return alerts

    # ═══════════ 事后验证(每30分钟)═══════════
    async def verify_outcomes(self):
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            rows = (await db.execute(
                select(ScanAlert).where(
                    ScanAlert.triggered_at >= now - timedelta(days=9),
                    ScanAlert.outcome_7d_pct.is_(None),
                )
            )).scalars().all()
        if not rows:
            return
        async with _MarketFetcher() as mf:
            for a in rows:
                updates = {}
                for label, hours in (("outcome_24h_pct", 24), ("outcome_72h_pct", 72), ("outcome_7d_pct", 168)):
                    if getattr(a, label) is not None:
                        continue
                    target = a.triggered_at + timedelta(hours=hours)
                    if now < target:
                        continue
                    try:
                        df = await mf.klines(a.symbol, "1h", limit=1,
                                             start_ms=int(target.timestamp() * 1000))
                        if df is not None and len(df) and a.price_at_alert:
                            px = float(df["close"].iloc[0])
                            updates[label] = round((px - a.price_at_alert) / a.price_at_alert * 100, 2)
                    except Exception:
                        continue
                if updates:
                    updates["verified_at"] = now
                    async with AsyncSessionLocal() as db:
                        await db.execute(sa_update(ScanAlert).where(ScanAlert.id == a.id).values(**updates))
                        await db.commit()

    # ═══════════ 内部:登记命中 ═══════════
    async def _register_hit(self, hit: ScanHit) -> Optional[ScanAlert]:
        coin_id = hit.symbol[:-4]
        attribution, attr_type = await self._attribute(coin_id, hit)

        alert = ScanAlert(
            symbol=hit.symbol, coin_id=coin_id, detector=hit.detector,
            triggered_at=datetime.now(timezone.utc),
            price_at_alert=hit.price, change_24h_pct=hit.change_24h_pct,
            volume_multiple=hit.volume_multiple, score=hit.score,
            details={**hit.details, "summary": hit.summary},
            attribution=attribution, attribution_type=attr_type,
        )
        async with AsyncSessionLocal() as db:
            db.add(alert)
            await db.commit()
            await db.refresh(alert)

        # 加入动态监控池(急跌类只记录不入池)
        if hit.detector != "spike_down":
            await self._upsert_watchlist(
                hit.symbol, reason=hit.detector, active=True,
                ttl_days=settings.scan_watchlist_ttl_days,
            )

        # 推送
        if self.pusher and settings.scan_push_enabled:
            try:
                from push.notifier import format_scan_alert_message
                sent = await self.pusher.send_markdown(
                    f"📡 市场扫描 · {coin_id}", format_scan_alert_message(alert))
                if sent:
                    async with AsyncSessionLocal() as db:
                        await db.execute(sa_update(ScanAlert).where(ScanAlert.id == alert.id)
                                         .values(is_sent=True))
                        await db.commit()
            except Exception as e:
                logger.warning(f"[扫描] 推送失败: {e}")

        logger.info(f"📡 扫描命中 [{hit.detector}] {hit.symbol} 分数{hit.score} | {hit.summary}")
        return alert

    # ═══════════ 内部:AI 消息面归因 ═══════════
    async def _attribute(self, coin_id: str, hit: ScanHit) -> tuple[str, str]:
        """
        查最近48h与该币相关的新闻;有→LLM归因;无→标记为疑似纯资金推动。
        归因只回答「为什么动」,不给操作建议。
        """
        news_texts = []
        try:
            since = datetime.now(timezone.utc) - timedelta(hours=48)
            async with AsyncSessionLocal() as db:
                rows = (await db.execute(
                    select(MarketNews.title, MarketNews.content)
                    .where(MarketNews.published_at >= since)
                    .order_by(MarketNews.published_at.desc()).limit(300)
                )).all()
            key = coin_id.upper()
            for title, content in rows:
                blob = f"{title or ''} {content or ''}"
                if key in blob.upper():
                    news_texts.append((title or "")[:120])
                if len(news_texts) >= 5:
                    break
        except Exception as e:
            logger.debug(f"[扫描] 新闻检索失败: {e}")

        if not news_texts:
            return ("近48小时未检索到相关消息,疑似纯资金推动的异动。"
                    "无消息驱动的暴涨回落风险更高,谨慎追高。", "flow_driven")

        if not self.llm:
            return ("检索到相关消息:" + ";".join(news_texts), "news_driven")

        try:
            system = ("你是加密市场分析师。根据给出的新闻标题,用不超过80字的中文说明该币异动"
                      "最可能的消息面原因,并评估消息强度(强/中/弱)。只做归因,不给任何买卖建议。")
            user = f"币种:{coin_id}\n异动:{hit.summary}\n相关新闻:\n" + "\n".join(f"- {t}" for t in news_texts)
            text = await self.llm.call_best(system, user, max_tokens=200)
            return (text.strip()[:400], "news_driven")
        except Exception as e:
            logger.debug(f"[扫描] LLM归因失败: {e}")
            return ("检索到相关消息:" + ";".join(news_texts), "news_driven")

    # ═══════════ 内部:冷却与监控池 ═══════════
    async def _in_cooldown(self, symbol: str, detectors: tuple, hours: int = 12) -> bool:
        since = datetime.now(timezone.utc) - timedelta(hours=hours)
        async with AsyncSessionLocal() as db:
            row = (await db.execute(
                select(ScanAlert.id).where(
                    ScanAlert.symbol == symbol,
                    ScanAlert.detector.in_(detectors),
                    ScanAlert.triggered_at >= since,
                ).limit(1)
            )).first()
        return row is not None

    async def _upsert_watchlist(self, symbol: str, reason: str, active: bool = True,
                                listed_at=None, phase=None, ttl_days: int = 14):
        now = datetime.now(timezone.utc)
        coin_id = symbol[:-4]
        async with AsyncSessionLocal() as db:
            existing = (await db.execute(
                select(WatchlistCoin).where(WatchlistCoin.symbol == symbol)
            )).scalar_one_or_none()
            if existing:
                existing.last_hit_at = now
                existing.expires_at = now + timedelta(days=ttl_days)
                if active:
                    existing.active = True
                if phase:
                    existing.lifecycle_phase = phase
            else:
                db.add(WatchlistCoin(
                    symbol=symbol, coin_id=coin_id, reason=reason,
                    listed_at=listed_at, added_at=now, last_hit_at=now,
                    expires_at=now + timedelta(days=ttl_days),
                    active=active, lifecycle_phase=phase,
                ))
            await db.commit()

    async def expire_watchlist(self):
        """TTL 过期的监控池条目自动停用"""
        now = datetime.now(timezone.utc)
        async with AsyncSessionLocal() as db:
            await db.execute(
                sa_update(WatchlistCoin)
                .where(WatchlistCoin.active == True,
                       WatchlistCoin.expires_at.isnot(None),
                       WatchlistCoin.expires_at < now,
                       WatchlistCoin.reason != "new_listing")
                .values(active=False)
            )
            await db.commit()
