"""
AlphaSentinel Web API
PRD V3.0 第11章「用户界面」
提供：策略配置、信号查询、推送管理、胜率统计
"""
from datetime import datetime, timezone, timedelta
from typing import Optional, List, Literal
from fastapi import FastAPI, Depends, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text, select, func, desc, and_
from loguru import logger

from config.settings import settings
from storage.database import get_db, check_db_connection, AsyncSessionLocal
from storage.models import (
    Signal, UserFeedback, StrategyConfig, MarketNews,
    IndicatorsSnapshot, PushLog, CrawlerStatus, NarrativeHeat
)
from storage.redis_client import redis_client


# ─── FastAPI 应用初始化 ───────────────────────────────────
app = FastAPI(
    title="AlphaSentinel API",
    description="加密货币智能辅助交易系统 - 后端API",
    version="3.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 生产环境请改为具体域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ─── Pydantic Schema ──────────────────────────────────────
class StrategyUpdateRequest(BaseModel):
    """策略配置更新请求"""
    weight_technical: float = Field(0.40, ge=0.1, le=0.7)
    weight_funding: float = Field(0.30, ge=0.05, le=0.6)
    weight_sentiment: float = Field(0.20, ge=0.05, le=0.5)
    weight_fundamental: float = Field(0.10, ge=0.02, le=0.3)
    buy_threshold: float = Field(25.0, ge=5, le=45)
    sell_threshold: float = Field(75.0, ge=55, le=95)
    llm_confidence_min: float = Field(0.70, ge=0.4, le=0.95)
    push_min_level: str = Field("L1")
    daily_push_limit: int = Field(20, ge=1, le=200)
    quiet_start_hour: int = Field(23, ge=0, le=23)
    quiet_end_hour: int = Field(7, ge=0, le=23)
    watched_coins: List[str] = Field(default_factory=list)
    execution_mode: Literal["off", "paper", "live"] = "off"


class FeedbackRequest(BaseModel):
    """用户反馈请求"""
    action: str  # executed_long|executed_short|ignored|remind_later
    note: Optional[str] = None
    pnl_pct: Optional[float] = None


class SignalResponse(BaseModel):
    """信号响应"""
    id: int
    coin_id: str
    signal_type: str
    level: str
    composite_score: float
    llm_reason: Optional[str]
    llm_confidence: Optional[float]
    price_at_signal: Optional[float]
    stop_loss_suggestion: Optional[float]
    take_profit_suggestion: Optional[float]
    position_suggestion_pct: Optional[float]
    created_at: datetime
    is_sent: bool

    class Config:
        from_attributes = True


# ─── V3.2.1: 可选令牌鉴权 ─────────────────────────────────
# DASHBOARD_TOKEN 为空时不启用(本机自用);设置后所有 /api/* 请求
# 必须携带 X-Auth-Token 头(或 ?token= 参数)。/health 与静态资源放行。
@app.middleware("http")
async def token_auth_middleware(request, call_next):
    token = settings.dashboard_token
    if token:
        path = request.url.path
        if path.startswith("/api/"):
            supplied = request.headers.get("X-Auth-Token") or request.query_params.get("token")
            if supplied != token:
                from fastapi.responses import JSONResponse
                return JSONResponse(status_code=401, content={"detail": "unauthorized"})
    return await call_next(request)


# ─── 启动/关闭事件 ────────────────────────────────────────
@app.on_event("startup")
async def startup():
    await check_db_connection()
    # 自动建表+迁移(幂等,与调度器共用 ensure_schema)
    try:
        from storage.database import ensure_schema, ensure_default_strategy_config
        await ensure_schema()
        await ensure_default_strategy_config()
        logger.info("✅ 数据库表初始化完成")

        # 初始化所有爬虫状态记录（不存在则插入）
        ALL_SOURCES = [
            "feixiaohao_news", "feixiaohao_price",
            "coinglass_funding", "coinglass_liquidation",
            "alternative_fear_greed", "coingecko_dominance",
            "whale_alert", "glassnode",
        ]
        async with AsyncSessionLocal() as db:
            for src in ALL_SOURCES:
                exists = await db.execute(
                    select(CrawlerStatus).where(CrawlerStatus.source == src)
                )
                if exists.scalar_one_or_none() is None:
                    db.add(CrawlerStatus(source=src, status="active", error_count=0))
            await db.commit()
        logger.info("✅ 爬虫状态记录初始化完成")

    except Exception as e:
        logger.warning(f"自动建表失败（可手动执行 init_db.sql）: {e}")
    try:
        await redis_client.connect()
        logger.info("✅ API服务启动完成")
    except Exception as e:
        logger.warning(f"Redis连接失败（可降级运行）: {e}")


@app.on_event("shutdown")
async def shutdown():
    await redis_client.disconnect()


# ─── 健康检查 ─────────────────────────────────────────────
@app.get("/health", tags=["System"])
async def health_check():
    """系统健康检查"""
    from config.live_config import get_effective_config
    db_ok = await check_db_connection()
    push_count = 0
    try:
        push_count = await _safe_push_count()
    except Exception:
        pass
    cfg = await get_effective_config()

    return {
        "status": "healthy" if db_ok else "degraded",
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "daily_push_count": push_count,
        "daily_push_limit": cfg["daily_push_limit"],
        "version": "3.0.0",
    }


# ─── 仪表盘 ───────────────────────────────────────────────
async def _safe_push_count() -> int:
    """获取当日推送计数;Redis 不可用时降级为0而不是让接口500"""
    try:
        return await redis_client.get_daily_push_count()
    except Exception as e:
        from loguru import logger
        logger.warning(f"Redis 不可用,推送计数降级为0: {e}")
        return 0


@app.get("/api/dashboard", tags=["Dashboard"])
async def get_dashboard(db: AsyncSession = Depends(get_db)):
    """获取仪表盘数据"""
    from config.live_config import get_effective_config
    cfg = await get_effective_config()
    # 最新综合评分（各币种）
    latest_scores = {}
    for coin_id in cfg["watched_coins"]:
        result = await db.execute(
            select(IndicatorsSnapshot)
            .where(IndicatorsSnapshot.coin_id == coin_id)
            .order_by(desc(IndicatorsSnapshot.ts))
            .limit(1)
        )
        snap = result.scalar_one_or_none()
        if snap:
            latest_scores[coin_id] = {
                "composite_score": snap.composite_score,
                "score_technical":  snap.score_technical,
                "score_funding":    snap.score_funding,
                "score_sentiment":  snap.score_sentiment,
                "score_fundamental": snap.score_fundamental,
                "rsi_14": snap.rsi_14,
                "funding_rate": snap.funding_rate,
                "fear_greed": snap.fear_greed_index,
                "regime": snap.regime,
                "ts": snap.ts.isoformat() if snap.ts else None,
            }

    # 最新信号列表（最近24小时）
    one_day_ago = datetime.now(timezone.utc) - timedelta(hours=24)
    result = await db.execute(
        select(Signal)
        .where(Signal.created_at >= one_day_ago)
        .order_by(desc(Signal.created_at))
        .limit(10)
    )
    recent_signals = result.scalars().all()

    # 爬虫状态
    result = await db.execute(select(CrawlerStatus))
    crawler_statuses = result.scalars().all()

    return {
        "latest_scores": latest_scores,
        "recent_signals": [
            {
                "id": s.id,
                "coin_id": s.coin_id,
                "signal_type": s.signal_type,
                "level": s.level,
                "composite_score": s.composite_score,
                "price_at_signal": float(s.price_at_signal) if s.price_at_signal else None,
                "created_at": s.created_at.isoformat(),
                "is_sent": s.is_sent,
            }
            for s in recent_signals
        ],
        "crawler_status": [
            {
                "source": c.source,
                "status": c.status,
                "last_success": c.last_success.isoformat() if c.last_success else None,
                "error_count": c.error_count,
            }
            for c in crawler_statuses
        ],
        "push_today": await _safe_push_count(),
    }


# ─── 信号管理 ─────────────────────────────────────────────
@app.get("/api/signals", tags=["Signals"])
async def get_signals(
    coin_id: Optional[str] = None,
    level: Optional[str] = None,
    signal_type: Optional[str] = None,
    hours: int = Query(24, ge=1, le=168),
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """查询历史信号"""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    query = select(Signal).where(Signal.created_at >= since)

    if coin_id:
        query = query.where(Signal.coin_id == coin_id.upper())
    if level:
        query = query.where(Signal.level == level)
    if signal_type:
        query = query.where(Signal.signal_type == signal_type)

    query = query.order_by(desc(Signal.created_at)).limit(limit)
    result = await db.execute(query)
    signals = result.scalars().all()

    return {
        "total": len(signals),
        "signals": [
            {
                "id": s.id,
                "coin_id": s.coin_id,
                "signal_type": s.signal_type,
                "level": s.level,
                "composite_score": s.composite_score,
                "score_technical": s.score_technical,
                "score_funding": s.score_funding,
                "score_sentiment": s.score_sentiment,
                "score_fundamental": s.score_fundamental,
                "llm_reason": s.llm_reason,
                "llm_confidence": s.llm_confidence,
                "price_at_signal": float(s.price_at_signal) if s.price_at_signal else None,
                "stop_loss": float(s.stop_loss_suggestion) if s.stop_loss_suggestion else None,
                "take_profit": float(s.take_profit_suggestion) if s.take_profit_suggestion else None,
                "position_pct": s.position_suggestion_pct,
                "contradiction": s.contradiction_detected,
                "is_sent": s.is_sent,
                "created_at": s.created_at.isoformat(),
                # 事后验证结果
                "outcome_4h_pct": s.outcome_4h_pct,
                "outcome_8h_pct": s.outcome_8h_pct,
                "outcome_24h_pct": s.outcome_24h_pct,
                "is_win": s.is_win,
                "verified_at": s.verified_at.isoformat() if s.verified_at else None,
            }
            for s in signals
        ]
    }


@app.post("/api/signals/{signal_id}/feedback", tags=["Signals"])
async def submit_feedback(
    signal_id: int,
    feedback: FeedbackRequest,
    db: AsyncSession = Depends(get_db),
):
    """提交信号反馈（已执行/忽略）"""
    signal = await db.get(Signal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="信号不存在")

    valid_actions = {"executed_long", "executed_short", "ignored", "remind_later"}
    if feedback.action not in valid_actions:
        raise HTTPException(status_code=400, detail=f"无效操作：{feedback.action}")

    fb = UserFeedback(
        signal_id=signal_id,
        action=feedback.action,
        note=feedback.note,
        pnl_pct=feedback.pnl_pct,
    )
    db.add(fb)
    await db.commit()

    return {"success": True, "message": f"反馈已记录: {feedback.action}"}


# ─── 策略配置 ─────────────────────────────────────────────
@app.get("/api/strategy", tags=["Strategy"])
async def get_strategy(db: AsyncSession = Depends(get_db)):
    """获取当前策略配置"""
    result = await db.execute(
        select(StrategyConfig).where(StrategyConfig.is_active == True).limit(1)
    )
    cfg = result.scalar_one_or_none()
    if not cfg:
        raise HTTPException(status_code=404, detail="策略配置不存在")

    return {
        "id": cfg.id,
        "name": cfg.name,
        "weights": {
            "technical": cfg.weight_technical,
            "funding": cfg.weight_funding,
            "sentiment": cfg.weight_sentiment,
            "fundamental": cfg.weight_fundamental,
        },
        "thresholds": {
            "buy": cfg.buy_threshold,
            "sell": cfg.sell_threshold,
            "llm_confidence_min": cfg.llm_confidence_min,
        },
        "push": {
            "min_level": cfg.push_min_level,
            "daily_limit": cfg.daily_push_limit,
            "quiet_start": cfg.quiet_start_hour,
            "quiet_end": cfg.quiet_end_hour,
        },
        "watched_coins": cfg.watched_coins,
        "execution_mode": cfg.execution_mode,
        "updated_at": cfg.updated_at.isoformat() if cfg.updated_at else None,
    }


@app.put("/api/strategy", tags=["Strategy"])
async def update_strategy(
    update: StrategyUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    """更新策略配置（热重载，无需重启）"""
    # 验证权重之和=1.0
    total_weight = (
        update.weight_technical + update.weight_funding +
        update.weight_sentiment + update.weight_fundamental
    )
    if abs(total_weight - 1.0) > 0.001:
        raise HTTPException(
            status_code=400,
            detail=f"四维权重之和必须=1.0，当前={total_weight:.3f}"
        )

    result = await db.execute(
        select(StrategyConfig).where(StrategyConfig.is_active == True).limit(1)
    )
    cfg = result.scalar_one_or_none()
    if not cfg:
        cfg = StrategyConfig(name="default", is_active=True)
        db.add(cfg)

    cfg.weight_technical = update.weight_technical
    cfg.weight_funding = update.weight_funding
    cfg.weight_sentiment = update.weight_sentiment
    cfg.weight_fundamental = update.weight_fundamental
    cfg.buy_threshold = update.buy_threshold
    cfg.sell_threshold = update.sell_threshold
    cfg.llm_confidence_min = update.llm_confidence_min
    cfg.push_min_level = update.push_min_level
    cfg.daily_push_limit = update.daily_push_limit
    cfg.quiet_start_hour = update.quiet_start_hour
    cfg.quiet_end_hour = update.quiet_end_hour
    cfg.execution_mode = update.execution_mode

    cleaned_coins = [c.strip().upper() for c in update.watched_coins if c.strip()]
    if not cleaned_coins:
        raise HTTPException(status_code=400, detail="监控币种不能为空，至少保留一个")
    cfg.watched_coins = cleaned_coins

    await db.commit()
    logger.info(f"✅ 策略配置已更新（热重载）")

    return {"success": True, "message": "策略配置已更新，将在下次计算周期生效"}


# ─── 快讯与新闻 ───────────────────────────────────────────
@app.get("/api/news", tags=["News"])
async def get_news(
    hours: int = Query(6, ge=1, le=48),
    narrative_tag: Optional[str] = None,
    min_sentiment: Optional[float] = None,
    limit: int = Query(30, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """查询快讯列表"""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    query = select(MarketNews).where(MarketNews.published_at >= since)

    if narrative_tag:
        query = query.where(MarketNews.llm_narrative_tag == narrative_tag)
    if min_sentiment is not None:
        query = query.where(func.abs(MarketNews.llm_sentiment_short) >= min_sentiment)

    query = query.order_by(desc(MarketNews.published_at)).limit(limit)
    result = await db.execute(query)
    news_list = result.scalars().all()

    return {
        "total": len(news_list),
        "news": [
            {
                "id": n.id,
                "title": n.title,
                "content": n.content[:200] if n.content else None,
                "source": n.source,
                "published_at": n.published_at.isoformat(),
                "tags": n.tags,
                "affected_coins": n.affected_coins,
                "llm_sentiment_short": n.llm_sentiment_short,
                "llm_sentiment_mid": n.llm_sentiment_mid,
                "llm_confidence": n.llm_confidence,
                "llm_narrative_tag": n.llm_narrative_tag,
                "llm_reason": n.llm_reason,
            }
            for n in news_list
        ]
    }


# ─── 胜率统计（信号质量报告）────────────────────────────────
@app.get("/api/performance", tags=["Analytics"])
async def get_performance(
    days: int = Query(30, ge=7, le=365),
    db: AsyncSession = Depends(get_db),
):
    """信号质量统计（PRD 7.3 用户反馈闭环）"""
    since = datetime.now(timezone.utc) - timedelta(days=days)

    # 查询有反馈的信号
    result = await db.execute(
        select(Signal, UserFeedback)
        .join(UserFeedback, Signal.id == UserFeedback.signal_id)
        .where(Signal.created_at >= since)
    )
    rows = result.all()

    if not rows:
        return {"message": "暂无反馈数据", "days": days}

    # 统计
    total = len(rows)
    executed = sum(1 for _, fb in rows if fb.action in ("executed_long", "executed_short"))
    ignored = sum(1 for _, fb in rows if fb.action == "ignored")

    # 按信号类型分组
    by_type: dict = {}
    for sig, fb in rows:
        t = sig.signal_type
        if t not in by_type:
            by_type[t] = {"count": 0, "executed": 0, "pnl_sum": 0, "pnl_count": 0}
        by_type[t]["count"] += 1
        if fb.action in ("executed_long", "executed_short"):
            by_type[t]["executed"] += 1
        if fb.pnl_pct is not None:
            by_type[t]["pnl_sum"] += fb.pnl_pct
            by_type[t]["pnl_count"] += 1

    # 计算胜率
    signal_stats = {}
    for signal_type, data in by_type.items():
        win_rate = data["executed"] / data["count"] if data["count"] > 0 else 0
        avg_pnl = data["pnl_sum"] / data["pnl_count"] if data["pnl_count"] > 0 else None
        signal_stats[signal_type] = {
            "total": data["count"],
            "executed": data["executed"],
            "execution_rate": round(win_rate * 100, 1),
            "avg_pnl_pct": round(avg_pnl, 2) if avg_pnl is not None else None,
        }

    return {
        "period_days": days,
        "total_signals_with_feedback": total,
        "executed_count": executed,
        "ignored_count": ignored,
        "execution_rate": round(executed / total * 100, 1) if total > 0 else 0,
        "by_signal_type": signal_stats,
    }


# ─── 推送测试 ─────────────────────────────────────────────
@app.post("/api/push/test", tags=["Push"])
async def test_push(channel: str = Query("dingtalk", enum=["dingtalk", "wechat"])):
    """发送测试推送消息"""
    from push.notifier import DingTalkPusher, WeChatPusher
    test_content = f"""🧪 **AlphaSentinel 推送测试**
━━━━━━━━━━━━━━━━━━━━━━
✅ 推送通道正常
📡 通道：{channel}
🕐 时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
━━━━━━━━━━━━━━━━━━━━━━
这是一条测试消息，系统运行正常。"""

    success = False
    if channel == "dingtalk":
        pusher = DingTalkPusher()
        success = await pusher.send_markdown("AlphaSentinel 推送测试", test_content)
    else:
        pusher = WeChatPusher()
        success = await pusher.send_markdown(test_content)

    return {
        "success": success,
        "channel": channel,
        "message": "推送成功" if success else "推送失败，请检查Webhook配置",
    }


# ─── 指标监控 ─────────────────────────────────────────────
@app.get("/api/indicators/{coin_id}", tags=["Indicators"])
async def get_indicators(
    coin_id: str,
    hours: int = Query(24, ge=1, le=168),
    db: AsyncSession = Depends(get_db),
):
    """获取币种指标历史"""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    result = await db.execute(
        select(IndicatorsSnapshot)
        .where(and_(
            IndicatorsSnapshot.coin_id == coin_id.upper(),
            IndicatorsSnapshot.ts >= since,
        ))
        .order_by(desc(IndicatorsSnapshot.ts))
        .limit(200)
    )
    snapshots = result.scalars().all()

    return {
        "coin_id": coin_id.upper(),
        "count": len(snapshots),
        "indicators": [
            {
                "ts": s.ts.isoformat(),
                "composite_score": s.composite_score,
                "score_technical": s.score_technical,
                "score_funding": s.score_funding,
                "score_sentiment": s.score_sentiment,
                "score_fundamental": s.score_fundamental,
                "rsi_14": s.rsi_14,
                "macd_histogram": s.macd_histogram,
                "bb_position": s.bb_position,
                "funding_rate": s.funding_rate,
                "fear_greed_index": s.fear_greed_index,
                "contradiction_detected": s.contradiction_detected,
            }
            for s in snapshots
        ]
    }


# ─── 回测接口（PRD第10章）────────────────────────────────
from pydantic import BaseModel as PydanticBase

class BacktestRequest(PydanticBase):
    coin_id: str = "BTC"
    start_date: str  # "2024-01-01"
    end_date: str    # "2025-01-01"
    initial_capital: float = 10000.0
    fee_rate: float = 0.001
    slippage_rate: float = 0.0005
    position_mode: str = "signal_strength"
    stop_loss_pct: float = 0.05
    take_profit_pct: float = 0.10
    weight_technical: float = 0.40
    weight_funding: float = 0.30
    weight_sentiment: float = 0.20
    weight_fundamental: float = 0.10
    buy_threshold: float = 25.0
    sell_threshold: float = 75.0

@app.post("/api/backtest", tags=["Backtest"])
async def run_backtest(req: BacktestRequest, db: AsyncSession = Depends(get_db)):
    """运行策略回测（V3.1: 与实盘同一评分路径；只用真实K线，绝不用模拟数据）"""
    from backtest.engine import BacktestEngine, BacktestConfig
    from storage.models import PriceHistory
    import pandas as pd

    try:
        start = datetime.fromisoformat(req.start_date).replace(tzinfo=timezone.utc)
        end = datetime.fromisoformat(req.end_date).replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(400, "日期格式错误，使用 YYYY-MM-DD")

    if (end - start).days > 1095:
        raise HTTPException(400, "回测时间跨度最长3年")

    # 优先用库里的真实K线
    kline_source = f"binance_{settings.kline_interval}"
    result = await db.execute(
        select(PriceHistory)
        .where(and_(
            PriceHistory.coin_id == req.coin_id.upper(),
            PriceHistory.source == kline_source,
            PriceHistory.ts >= start, PriceHistory.ts <= end,
        ))
        .order_by(PriceHistory.ts)
    )
    rows = result.scalars().all()

    funding_df, fgi_df = None, None
    if len(rows) >= 200:
        df = pd.DataFrame([{
            "open": float(r.open or r.close), "high": float(r.high or r.close),
            "low": float(r.low or r.close), "close": float(r.close),
            "volume": float(r.volume or 0),
        } for r in rows], index=[r.ts for r in rows])
        data_source = f"database ({kline_source})"
    else:
        # 库里K线不够 → 直接从Binance拉取真实历史（不再使用随机模拟数据）
        try:
            from backtest.data_loader import load_backtest_data
            df, funding_df, fgi_df = await load_backtest_data(
                req.coin_id.upper(), start, end, interval=settings.kline_interval
            )
            data_source = "binance_api"
        except Exception as e:
            raise HTTPException(
                502, f"数据库真实K线不足({len(rows)}根)且Binance拉取失败: {e}。"
                     f"请检查网络或先让调度器积累K线数据。"
            )
        if len(df) < 200:
            raise HTTPException(400, f"该时间段真实K线仅{len(df)}根，请扩大时间范围")

    strategy_cfg = settings.model_copy(update={
        "weight_technical": req.weight_technical,
        "weight_funding": req.weight_funding,
        "weight_sentiment": req.weight_sentiment,
        "weight_fundamental": req.weight_fundamental,
    })
    config = BacktestConfig(
        start_date=start, end_date=end, coin_id=req.coin_id.upper(),
        initial_capital=req.initial_capital, fee_rate=req.fee_rate,
        slippage_rate=req.slippage_rate, position_mode=req.position_mode,
        stop_loss_pct=req.stop_loss_pct, take_profit_pct=req.take_profit_pct,
        buy_threshold=req.buy_threshold, sell_threshold=req.sell_threshold,
    )

    engine = BacktestEngine(strategy_cfg)
    report = await engine.run(config, df, funding_df=funding_df, fgi_df=fgi_df)

    return {
        "data_source": data_source,
        "data_rows": len(df),
        "warning": None,
        "metrics": {
            "total_return_pct": report.total_return_pct,
            "annualized_return_pct": report.annualized_return_pct,
            "max_drawdown_pct": report.max_drawdown_pct,
            "sharpe_ratio": report.sharpe_ratio,
            "signal_win_rate": report.signal_win_rate,
            "expectancy_pct": report.expectancy_pct,
            "profit_loss_ratio": report.profit_loss_ratio,
            "max_consecutive_losses": report.max_consecutive_losses,
            "avg_signals_per_day": report.avg_signals_per_day,
            "total_signals": report.total_signals,
            "winning_trades": report.winning_trades,
            "losing_trades": report.losing_trades,
            "total_costs_paid": round(report.total_costs_paid, 2),
            "benchmark_return_pct": report.benchmark_return_pct,
            "alpha": report.alpha,
        },
        "regime_breakdown": report.regime_breakdown,
        "equity_curve": report.equity_curve,
        "signal_marks": report.signal_marks,
        "trades": report.trades[-50:],
    }


# ─── V3.2.2: 手动长期监控 ─────────────────────────────────
import re as _re
_SYMBOL_RE = _re.compile(r"^[A-Z0-9]{2,15}$")


@app.post("/api/watchlist/manual", tags=["Watchlist"])
async def add_manual_watch(body: dict, db: AsyncSession = Depends(get_db)):
    """
    手动添加币种到长期监控池。
    入参: {"coin": "PEPE"} 或 {"symbol": "PEPEUSDT"}
    会校验该交易对在 Binance 现货真实存在,存在才加入并立即拉一次K线。
    """
    from storage.models import WatchlistCoin
    raw = (body.get("symbol") or body.get("coin") or "").strip().upper()
    if not raw:
        raise HTTPException(400, "请提供 coin 或 symbol")
    symbol = raw if raw.endswith("USDT") else raw + "USDT"
    coin_id = symbol[:-4]
    if not _SYMBOL_RE.match(coin_id):
        raise HTTPException(400, f"非法币种名: {raw}")

    # 校验 Binance 现货真实存在(带超时;网络不通时降级为"未验证仍加入")
    from crawler.binance_data import BinanceKlinesCrawler
    import asyncio as _asyncio
    validated = None  # True=确认存在, False=确认不存在, None=无法验证
    try:
        async with BinanceKlinesCrawler(interval="1d", limit=1) as c:
            rows = await _asyncio.wait_for(c.fetch_symbol(coin_id, symbol, limit=1), timeout=8)
        validated = bool(rows)
    except _asyncio.TimeoutError:
        validated = None
    except Exception:
        validated = None
    if validated is False:
        raise HTTPException(404, f"Binance 现货未找到交易对 {symbol},请确认币种名称正确")

    # upsert
    existing = (await db.execute(
        select(WatchlistCoin).where(WatchlistCoin.symbol == symbol)
    )).scalar_one_or_none()
    now = datetime.now(timezone.utc)
    if existing:
        existing.active = True
        existing.reason = "manual"
        existing.expires_at = None  # 手动添加的永不自动过期
        existing.last_hit_at = now
    else:
        db.add(WatchlistCoin(
            symbol=symbol, coin_id=coin_id, reason="manual",
            added_at=now, last_hit_at=now, expires_at=None, active=True,
        ))
    await db.commit()
    msg = f"{coin_id} 已加入长期监控,下个周期开始采集K线与评分"
    if validated is None:
        msg += "(注:当前无法连接交易所校验该交易对,若币种名有误将采集不到数据)"
    return {"ok": True, "symbol": symbol, "coin_id": coin_id,
            "validated": validated, "message": msg}


@app.get("/api/watchlist/manual", tags=["Watchlist"])
async def list_manual_watch(db: AsyncSession = Depends(get_db)):
    """手动监控列表(含最新评分,如已有快照)"""
    from storage.models import WatchlistCoin, IndicatorsSnapshot
    rows = (await db.execute(
        select(WatchlistCoin)
        .where(WatchlistCoin.reason == "manual", WatchlistCoin.active == True)
        .order_by(desc(WatchlistCoin.added_at))
    )).scalars().all()
    out = []
    for w in rows:
        snap = (await db.execute(
            select(IndicatorsSnapshot).where(IndicatorsSnapshot.coin_id == w.coin_id)
            .order_by(desc(IndicatorsSnapshot.ts)).limit(1)
        )).scalar_one_or_none()
        out.append({
            "symbol": w.symbol, "coin_id": w.coin_id,
            "added_at": w.added_at.isoformat() if w.added_at else None,
            "composite_score": snap.composite_score if snap else None,
            "rsi_14": snap.rsi_14 if snap else None,
            "regime": snap.regime if snap else None,
            "score_ts": snap.ts.isoformat() if snap and snap.ts else None,
            "has_data": snap is not None,
        })
    return {"total": len(out), "coins": out}


@app.delete("/api/watchlist/manual/{symbol}", tags=["Watchlist"])
async def remove_manual_watch(symbol: str, db: AsyncSession = Depends(get_db)):
    """移出手动监控"""
    from storage.models import WatchlistCoin
    symbol = symbol.upper()
    if not symbol.endswith("USDT"):
        symbol += "USDT"
    res = (await db.execute(
        select(WatchlistCoin).where(WatchlistCoin.symbol == symbol)
    )).scalar_one_or_none()
    if not res:
        raise HTTPException(404, "该币种不在监控池中")
    res.active = False
    await db.commit()
    return {"ok": True, "message": f"{res.coin_id} 已移出监控"}


# ─── V3.2: 市场扫描接口 ───────────────────────────────────
@app.get("/api/scanner/alerts", tags=["Scanner"])
async def get_scan_alerts(
    hours: int = Query(72, ge=1, le=720),
    detector: Optional[str] = None,
    limit: int = Query(100, ge=1, le=300),
    db: AsyncSession = Depends(get_db),
):
    """扫描警报流(含事后验证结果)"""
    from storage.models import ScanAlert
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    q = select(ScanAlert).where(ScanAlert.triggered_at >= since)
    if detector:
        q = q.where(ScanAlert.detector == detector)
    rows = (await db.execute(q.order_by(desc(ScanAlert.triggered_at)).limit(limit))).scalars().all()
    return {"total": len(rows), "alerts": [{
        "id": a.id, "symbol": a.symbol, "coin_id": a.coin_id, "detector": a.detector,
        "triggered_at": a.triggered_at.isoformat(), "price_at_alert": a.price_at_alert,
        "change_24h_pct": a.change_24h_pct, "volume_multiple": a.volume_multiple,
        "score": a.score, "summary": (a.details or {}).get("summary"),
        "details": a.details, "attribution": a.attribution,
        "attribution_type": a.attribution_type,
        "outcome_24h_pct": a.outcome_24h_pct, "outcome_72h_pct": a.outcome_72h_pct,
        "outcome_7d_pct": a.outcome_7d_pct,
    } for a in rows]}


@app.get("/api/scanner/watchlist", tags=["Scanner"])
async def get_watchlist(db: AsyncSession = Depends(get_db)):
    """动态监控池 + 新币生命周期"""
    from storage.models import WatchlistCoin
    rows = (await db.execute(
        select(WatchlistCoin).where(WatchlistCoin.active == True)
        .order_by(desc(WatchlistCoin.last_hit_at)).limit(200)
    )).scalars().all()
    now = datetime.now(timezone.utc)
    return {"total": len(rows), "coins": [{
        "symbol": w.symbol, "coin_id": w.coin_id, "reason": w.reason,
        "lifecycle_phase": w.lifecycle_phase,
        "listed_at": w.listed_at.isoformat() if w.listed_at else None,
        "age_days": (now - w.listed_at).days if w.listed_at else None,
        "listing_high": w.listing_high,
        "drawdown_pct": round((w.listing_high - w.listing_low_after_high) / w.listing_high * 100, 1)
            if w.listing_high and w.listing_low_after_high else None,
        "added_at": w.added_at.isoformat() if w.added_at else None,
        "last_hit_at": w.last_hit_at.isoformat() if w.last_hit_at else None,
        "expires_at": w.expires_at.isoformat() if w.expires_at else None,
    } for w in rows]}


@app.get("/api/scanner/stats", tags=["Scanner"])
async def get_scanner_stats(days: int = Query(90, ge=7, le=365), db: AsyncSession = Depends(get_db)):
    """每类探测模式的事后收益统计——回答「这个模式到底有没有用」"""
    from storage.models import ScanAlert
    since = datetime.now(timezone.utc) - timedelta(days=days)
    rows = (await db.execute(
        select(ScanAlert).where(ScanAlert.triggered_at >= since)
    )).scalars().all()

    stats: dict = {}
    for a in rows:
        s = stats.setdefault(a.detector, {
            "total_alerts": 0, "verified_24h": 0, "up_24h": 0,
            "sum_24h": 0.0, "sum_72h": 0.0, "n_72h": 0, "sum_7d": 0.0, "n_7d": 0,
        })
        s["total_alerts"] += 1
        if a.outcome_24h_pct is not None:
            s["verified_24h"] += 1
            s["sum_24h"] += a.outcome_24h_pct
            if a.outcome_24h_pct > 0:
                s["up_24h"] += 1
        if a.outcome_72h_pct is not None:
            s["n_72h"] += 1; s["sum_72h"] += a.outcome_72h_pct
        if a.outcome_7d_pct is not None:
            s["n_7d"] += 1; s["sum_7d"] += a.outcome_7d_pct

    out = {}
    for det, s in stats.items():
        out[det] = {
            "total_alerts": s["total_alerts"],
            "verified": s["verified_24h"],
            "up_rate_24h_pct": round(s["up_24h"] / s["verified_24h"] * 100, 1) if s["verified_24h"] else None,
            "avg_24h_pct": round(s["sum_24h"] / s["verified_24h"], 2) if s["verified_24h"] else None,
            "avg_72h_pct": round(s["sum_72h"] / s["n_72h"], 2) if s["n_72h"] else None,
            "avg_7d_pct": round(s["sum_7d"] / s["n_7d"], 2) if s["n_7d"] else None,
        }
    return {"days": days, "by_detector": out,
            "note": "avg_*为警报触发后的平均涨跌幅(未扣成本)。持续为负说明该模式是追高陷阱,应停用或反向解读。"}


# ─── V3.1: 模拟/实盘交易状态接口 ──────────────────────────
@app.get("/api/execution/status", tags=["Execution"])
async def get_execution_status(db: AsyncSession = Depends(get_db)):
    """执行层状态：模式(数据库生效值,反映调度器实际采用的模式)、账户净值、持仓、风控状态、最近交易"""
    import json as _json
    from pathlib import Path
    from storage.models import PriceHistory
    from config.live_config import get_effective_config
    data_dir = Path(os.environ.get("ALPHASENTINEL_DATA_DIR", "data"))
    state_file = data_dir / "paper_state.json"
    trades_file = data_dir / "paper_trades.jsonl"

    effective_mode = (await get_effective_config())["execution_mode"]
    resp = {
        "mode": effective_mode,
        "state": None,
        "trades": [],
        "stats": None,
    }
    if state_file.exists():
        try:
            with open(state_file, encoding="utf-8") as f:
                resp["state"] = _json.load(f)
        except Exception:
            pass
    elif effective_mode != "off":
        # 模式已开启但尚未发生过第一笔交易，返回初始状态而不是 None
        resp["state"] = {
            "cash": settings.paper_initial_capital,
            "initial_capital": settings.paper_initial_capital,
            "positions": {},
        }

    if resp["state"] is not None:
        # 按最新现价重新估值持仓(浮动盈亏),而不是把开仓名义金额原样加到净值里——
        # 后者会让净值看起来"凭空"多出整个仓位大小,和真实涨跌无关。
        positions = resp["state"].get("positions") or {}
        equity = resp["state"]["cash"]
        for coin_id, pos in positions.items():
            result = await db.execute(
                select(PriceHistory.close)
                .where(PriceHistory.coin_id == coin_id)
                .order_by(desc(PriceHistory.ts))
                .limit(1)
            )
            last_close = result.scalar_one_or_none()
            current_price = float(last_close) if last_close is not None else pos["entry_price"]
            pnl_pct = (current_price - pos["entry_price"]) / pos["entry_price"]
            if pos["direction"] == "short":
                pnl_pct = -pnl_pct
            unrealized = pos["notional"] * pnl_pct
            pos["current_price"] = current_price
            pos["unrealized_pnl_usd"] = round(unrealized, 2)
            pos["unrealized_pnl_pct"] = round(pnl_pct * 100, 3)
            equity += unrealized
        init = resp["state"].get("initial_capital") or equity
        resp["equity"] = round(equity, 2)
        resp["return_pct"] = round((equity - init) / init * 100, 2) if init else 0

    if trades_file.exists():
        try:
            lines = trades_file.read_text(encoding="utf-8").strip().split("\n")
            trades = [_json.loads(l) for l in lines if l.strip()]
            resp["trades"] = trades[-100:][::-1]
            closed = [t for t in trades if "net_pnl_usd" in t]
            if closed:
                wins = [t for t in closed if t["net_pnl_usd"] > 0]
                resp["stats"] = {
                    "total_trades": len(closed),
                    "win_rate_pct": round(len(wins) / len(closed) * 100, 1),
                    "total_net_pnl_usd": round(sum(t["net_pnl_usd"] for t in closed), 2),
                    "expectancy_pct": round(
                        sum(t.get("net_pnl_pct", 0) for t in closed) / len(closed), 3),
                }
        except Exception:
            pass
    return resp


@app.get("/api/klines/{coin_id}", tags=["Indicators"])
async def get_klines(
    coin_id: str,
    limit: int = Query(200, ge=30, le=500),
    db: AsyncSession = Depends(get_db),
):
    """真实K线（前端画价格图用）"""
    from storage.models import PriceHistory
    kline_source = f"binance_{settings.kline_interval}"
    result = await db.execute(
        select(PriceHistory)
        .where(and_(PriceHistory.coin_id == coin_id.upper(),
                    PriceHistory.source == kline_source))
        .order_by(desc(PriceHistory.ts))
        .limit(limit)
    )
    rows = list(reversed(result.scalars().all()))
    return {
        "coin_id": coin_id.upper(),
        "interval": settings.kline_interval,
        "klines": [{
            "ts": r.ts.isoformat(),
            "open": float(r.open or r.close), "high": float(r.high or r.close),
            "low": float(r.low or r.close), "close": float(r.close),
            "volume": float(r.volume or 0),
        } for r in rows],
    }


# ─── 叙事热点接口 ─────────────────────────────────────────
@app.get("/api/narratives", tags=["Analysis"])
async def get_narratives(hours: int = Query(24, ge=1, le=168), db: AsyncSession = Depends(get_db)):
    """获取叙事热点数据"""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    result = await db.execute(
        select(NarrativeHeat).where(NarrativeHeat.ts >= since).order_by(desc(NarrativeHeat.ts)).limit(50)
    )
    narratives = result.scalars().all()
    return {"narratives": [{"tag": n.tag, "heat": n.heat, "trend": n.trend, "coins": n.related_coins, "ts": n.ts.isoformat()} for n in narratives]}


# ─── 推送日志接口 ─────────────────────────────────────────
@app.get("/api/push/logs", tags=["Push"])
async def get_push_logs(hours: int = Query(24, ge=1, le=168), db: AsyncSession = Depends(get_db)):
    """获取推送历史日志"""
    since = datetime.now(timezone.utc) - timedelta(hours=hours)
    result = await db.execute(
        select(PushLog).where(PushLog.sent_at >= since).order_by(desc(PushLog.sent_at)).limit(100)
    )
    logs = result.scalars().all()
    return {"logs": [{"id": l.id, "channel": l.channel, "status": l.status, "error_msg": l.error_msg, "sent_at": l.sent_at.isoformat()} for l in logs]}


# ─── 周报手动触发 ─────────────────────────────────────────
@app.post("/api/weekly-report", tags=["Push"])
async def trigger_weekly_report(db: AsyncSession = Depends(get_db)):
    """手动触发信号质量周报"""
    since = datetime.now(timezone.utc) - timedelta(days=7)
    result = await db.execute(
        select(Signal, UserFeedback).join(UserFeedback, Signal.id == UserFeedback.signal_id).where(Signal.created_at >= since)
    )
    rows = result.all()
    total = len(rows)
    if total == 0:
        return {"message": "本周暂无反馈数据，无法生成周报"}

    winning = sum(1 for s, f in rows if f.pnl_pct and f.pnl_pct > 0)
    win_rate = round(winning / total * 100, 1)
    avg_pnl = round(sum(f.pnl_pct for s, f in rows if f.pnl_pct) / max(1, sum(1 for s, f in rows if f.pnl_pct)), 2)

    report_text = f"""📊 **AlphaSentinel 周报** | {datetime.now().strftime('%Y-%m-%d')}
━━━━━━━━━━━━━━━━━━━━━━
本周信号统计（有效反馈 {total} 条）
✅ 胜率：{win_rate}%  |  平均盈亏：{avg_pnl:+.2f}%
{"⚠️ 策略退化预警：胜率低于40%，建议检查参数" if win_rate < 40 else "💪 策略表现正常，继续保持"}
━━━━━━━━━━━━━━━━━━━━━━
⚠️ 仅供参考，非投资建议"""

    from push.notifier import push_manager
    results = await push_manager.push_daily_report(report_text)
    return {"success": True, "win_rate": win_rate, "avg_pnl": avg_pnl, "push_results": results}


# ─── 静态文件服务（前端）──────────────────────────────────
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse
import os

_frontend_dir = os.path.join(os.path.dirname(__file__), '..', 'frontend')
if os.path.exists(_frontend_dir):
    app.mount("/static", StaticFiles(directory=_frontend_dir), name="static")

    @app.get("/", include_in_schema=False)
    @app.get("/ui", include_in_schema=False)
    @app.get("/ui/", include_in_schema=False)
    async def serve_ui():
        """前端管理界面入口(根路径直达)"""
        return FileResponse(os.path.join(_frontend_dir, 'index.html'))