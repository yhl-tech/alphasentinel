"""
SQLAlchemy ORM 模型
对应 scripts/init_db.sql 中的表结构
"""
from datetime import datetime
from decimal import Decimal
from typing import Optional
from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, Float, Integer,
    Numeric, SmallInteger, String, Text, UniqueConstraint,
    ForeignKey, func
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import relationship
import uuid

from storage.database import Base


class MarketNews(Base):
    __tablename__ = "market_news"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    news_id = Column(String(128), unique=True, nullable=False)
    source = Column(String(32), nullable=False, default="feixiaohao")
    title = Column(Text, nullable=False)
    content = Column(Text)
    published_at = Column(DateTime(timezone=True), nullable=False)
    crawled_at = Column(DateTime(timezone=True), default=func.now())
    tags = Column(JSONB, default=list)
    platform_sentiment = Column(SmallInteger)
    affected_coins = Column(JSONB, default=list)
    # LLM分析结果
    llm_sentiment_short = Column(Float)
    llm_sentiment_mid = Column(Float)
    llm_confidence = Column(Float)
    llm_narrative_tag = Column(String(64))
    llm_reason = Column(Text)
    llm_processed_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), default=func.now())


class PriceHistory(Base):
    __tablename__ = "price_history"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    coin_id = Column(String(16), nullable=False)
    ts = Column(DateTime(timezone=True), nullable=False)
    open = Column(Numeric(20, 8))
    high = Column(Numeric(20, 8))
    low = Column(Numeric(20, 8))
    close = Column(Numeric(20, 8), nullable=False)
    volume = Column(Numeric(30, 8))
    volume_usd = Column(Numeric(30, 2))
    market_cap = Column(Numeric(30, 2))
    source = Column(String(32), default="binance")

    __table_args__ = (UniqueConstraint("coin_id", "ts"),)


class IndicatorsSnapshot(Base):
    __tablename__ = "indicators_snapshot"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    coin_id = Column(String(16), nullable=False)
    ts = Column(DateTime(timezone=True), nullable=False)
    # 技术指标
    rsi_14 = Column(Float)
    macd_dif = Column(Float)
    macd_dea = Column(Float)
    macd_histogram = Column(Float)
    bb_upper = Column(Float)
    bb_mid = Column(Float)
    bb_lower = Column(Float)
    bb_width = Column(Float)
    bb_position = Column(Float)
    ma_5 = Column(Float)
    ma_20 = Column(Float)
    ma_60 = Column(Float)
    kdj_k = Column(Float)
    kdj_d = Column(Float)
    kdj_j = Column(Float)
    volume_ratio = Column(Float)
    regime = Column(String(16))  # V3.1: trend_up|trend_down|range|unknown
    # 资金面
    funding_rate = Column(Float)
    oi_usd = Column(Float)
    oi_change_pct = Column(Float)
    long_short_ratio = Column(Float)
    liquidation_1h = Column(Float)
    # 情绪面
    fear_greed_index = Column(Integer)
    llm_sentiment_avg = Column(Float)
    narrative_heat = Column(Float)
    # 基本面
    btc_dominance = Column(Float)
    nvt_ratio = Column(Float)
    mvrv_ratio = Column(Float)
    # 综合评分
    score_technical = Column(Float)
    score_funding = Column(Float)
    score_sentiment = Column(Float)
    score_fundamental = Column(Float)
    composite_score = Column(Float)
    # 矛盾检测
    contradiction_detected = Column(Boolean, default=False)
    contradiction_severity = Column(String(4))

    __table_args__ = (UniqueConstraint("coin_id", "ts"),)


class FundingRateHistory(Base):
    __tablename__ = "funding_rate_history"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    coin_id = Column(String(16), nullable=False)
    exchange = Column(String(32), nullable=False)
    rate = Column(Float, nullable=False)
    ts = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (UniqueConstraint("coin_id", "exchange", "ts"),)


class Signal(Base):
    __tablename__ = "signals"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    signal_uuid = Column(UUID(as_uuid=True), default=uuid.uuid4, unique=True)
    coin_id = Column(String(16), nullable=False)
    signal_type = Column(String(20), nullable=False)
    level = Column(String(4), nullable=False)
    composite_score = Column(Float)
    score_technical = Column(Float)
    score_funding = Column(Float)
    score_sentiment = Column(Float)
    score_fundamental = Column(Float)
    trigger_indicators = Column(JSONB, default=dict)
    llm_reason = Column(Text)
    llm_confidence = Column(Float)
    contradiction_detected = Column(Boolean, default=False)
    price_at_signal = Column(Numeric(20, 8))
    stop_loss_suggestion = Column(Numeric(20, 8))
    take_profit_suggestion = Column(Numeric(20, 8))
    position_suggestion_pct = Column(Float)
    created_at = Column(DateTime(timezone=True), default=func.now())
    sent_at = Column(DateTime(timezone=True))
    is_sent = Column(Boolean, default=False)

    # 信号事后验证字段（自动填充）
    outcome_4h_pct = Column(Float)       # 发出后4小时价格变化%
    outcome_8h_pct = Column(Float)       # 发出后8小时价格变化%
    outcome_24h_pct = Column(Float)      # 发出后24小时价格变化%
    is_win = Column(Boolean)             # 是否盈利（基于信号方向和结果）
    verified_at = Column(DateTime(timezone=True))  # 最后验证时间

    feedbacks = relationship("UserFeedback", back_populates="signal")
    push_logs = relationship("PushLog", back_populates="signal")


class UserFeedback(Base):
    __tablename__ = "user_feedback"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    signal_id = Column(BigInteger, ForeignKey("signals.id", ondelete="CASCADE"))
    action = Column(String(24), nullable=False)
    note = Column(Text)
    pnl_pct = Column(Float)
    created_at = Column(DateTime(timezone=True), default=func.now())

    signal = relationship("Signal", back_populates="feedbacks")


class PushLog(Base):
    __tablename__ = "push_log"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    signal_id = Column(BigInteger, ForeignKey("signals.id"))
    channel = Column(String(16), nullable=False)
    status = Column(String(16), nullable=False)
    response = Column(JSONB)
    error_msg = Column(Text)
    sent_at = Column(DateTime(timezone=True), default=func.now())

    signal = relationship("Signal", back_populates="push_logs")


class StrategyConfig(Base):
    __tablename__ = "strategy_config"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    name = Column(String(64), nullable=False, default="default")
    is_active = Column(Boolean, default=True)
    weight_technical = Column(Float, default=0.40)
    weight_funding = Column(Float, default=0.30)
    weight_sentiment = Column(Float, default=0.20)
    weight_fundamental = Column(Float, default=0.10)
    buy_threshold = Column(Float, default=25.0)
    sell_threshold = Column(Float, default=75.0)
    llm_confidence_min = Column(Float, default=0.70)
    contradiction_discount = Column(Float, default=0.30)
    push_min_level = Column(String(4), default="L1")
    daily_push_limit = Column(Integer, default=20)
    quiet_start_hour = Column(Integer, default=23)
    quiet_end_hour = Column(Integer, default=7)
    execution_mode = Column(String(8), default="off")
    watched_coins = Column(JSONB, default=list)
    custom_thresholds = Column(JSONB, default=dict)
    created_at = Column(DateTime(timezone=True), default=func.now())
    updated_at = Column(DateTime(timezone=True), default=func.now(), onupdate=func.now())


class NarrativeHeat(Base):
    __tablename__ = "narrative_heat"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    tag = Column(String(64), nullable=False)
    heat = Column(Float, nullable=False)
    trend = Column(String(16))
    related_coins = Column(JSONB, default=list)
    ts = Column(DateTime(timezone=True), default=func.now())


class CrawlerStatus(Base):
    __tablename__ = "crawler_status"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    source = Column(String(64), nullable=False, unique=True)
    last_success = Column(DateTime(timezone=True))
    last_error = Column(DateTime(timezone=True))
    error_count = Column(Integer, default=0)
    status = Column(String(16), default="active")
    error_msg = Column(Text)
    updated_at = Column(DateTime(timezone=True), default=func.now(), onupdate=func.now())

class ScanAlert(Base):
    """市场扫描警报（V3.2 异动探测）"""
    __tablename__ = "scan_alerts"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    symbol = Column(String(24), nullable=False)          # 交易对，如 LABUSDT
    coin_id = Column(String(16), nullable=False)         # 币种，如 LAB
    detector = Column(String(32), nullable=False)        # breakout|spike_up|spike_down|listing_recovery
    triggered_at = Column(DateTime(timezone=True), nullable=False, default=func.now())
    price_at_alert = Column(Float)
    change_24h_pct = Column(Float)
    volume_multiple = Column(Float)                      # 量能相对基线倍数
    score = Column(Float)                                # 0~100 异动强度
    details = Column(JSONB, default=dict)                # 探测器细节（盘整时长/带宽/回撤等）
    attribution = Column(Text)                           # LLM 消息面归因
    attribution_type = Column(String(16))                # news_driven|flow_driven|unknown
    # 事后验证（模式有效性统计的原始数据）
    outcome_24h_pct = Column(Float)
    outcome_72h_pct = Column(Float)
    outcome_7d_pct = Column(Float)
    verified_at = Column(DateTime(timezone=True))
    is_sent = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=func.now())


class WatchlistCoin(Base):
    """动态监控池（扫描命中自动加入，TTL 自动移出）"""
    __tablename__ = "watchlist_coins"

    id = Column(BigInteger, primary_key=True, autoincrement=True)
    symbol = Column(String(24), unique=True, nullable=False)
    coin_id = Column(String(16), nullable=False)
    reason = Column(String(32), nullable=False)          # 命中的探测器 / manual / new_listing
    listed_at = Column(DateTime(timezone=True))          # 新币上市时间（新币跟踪用）
    added_at = Column(DateTime(timezone=True), default=func.now())
    last_hit_at = Column(DateTime(timezone=True))
    expires_at = Column(DateTime(timezone=True))
    active = Column(Boolean, default=True)
    # 新币生命周期假设跟踪
    listing_high = Column(Float)                         # 上市后最高价
    listing_low_after_high = Column(Float)               # 高点后最低价（洗盘深度）
    lifecycle_phase = Column(String(24))                 # initial|washout|recovery|mature
