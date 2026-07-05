-- ══════════════════════════════════════════════════════
-- AlphaSentinel 数据库初始化脚本
-- PRD V3.0 第4章「数据处理与存储」
-- ══════════════════════════════════════════════════════

-- 启用扩展
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";  -- 文本搜索
-- CREATE EXTENSION IF NOT EXISTS "vector";  -- pgvector (安装后取消注释)

-- ─────────────────────────────────────────────────────
-- 1. 快讯新闻表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS market_news (
    id                    BIGSERIAL PRIMARY KEY,
    news_id               VARCHAR(128) UNIQUE NOT NULL,
    source                VARCHAR(32) NOT NULL DEFAULT 'feixiaohao',
    title                 TEXT NOT NULL,
    content               TEXT,
    published_at          TIMESTAMPTZ NOT NULL,
    crawled_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    tags                  JSONB DEFAULT '[]',
    platform_sentiment    SMALLINT,               -- 平台自带利多/利空标记
    affected_coins        JSONB DEFAULT '[]',     -- ["BTC", "ETH"]
    -- LLM分析结果（后处理填充）
    llm_sentiment_short   FLOAT,                  -- -10 到 +10，短期
    llm_sentiment_mid     FLOAT,                  -- -10 到 +10，中期
    llm_confidence        FLOAT,                  -- 0~1
    llm_narrative_tag     VARCHAR(64),            -- ETF|监管|链上|宏观|黑客...
    llm_reason            TEXT,
    llm_processed_at      TIMESTAMPTZ,
    -- 向量（pgvector安装后启用）
    -- embedding            vector(1536),
    created_at            TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_news_published ON market_news (published_at DESC);
CREATE INDEX IF NOT EXISTS idx_news_source ON market_news (source);
CREATE INDEX IF NOT EXISTS idx_news_narrative ON market_news (llm_narrative_tag);
CREATE INDEX IF NOT EXISTS idx_news_coins ON market_news USING gin(affected_coins);

-- ─────────────────────────────────────────────────────
-- 2. 行情价格历史表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS price_history (
    id          BIGSERIAL PRIMARY KEY,
    coin_id     VARCHAR(16) NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,
    open        DECIMAL(20, 8),
    high        DECIMAL(20, 8),
    low         DECIMAL(20, 8),
    close       DECIMAL(20, 8) NOT NULL,
    volume      DECIMAL(30, 8),
    volume_usd  DECIMAL(30, 2),
    market_cap  DECIMAL(30, 2),
    source      VARCHAR(32) DEFAULT 'binance',
    UNIQUE (coin_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_price_coin_ts ON price_history (coin_id, ts DESC);

-- ─────────────────────────────────────────────────────
-- 3. 指标快照表（核心计算结果）
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS indicators_snapshot (
    id              BIGSERIAL PRIMARY KEY,
    coin_id         VARCHAR(16) NOT NULL,
    ts              TIMESTAMPTZ NOT NULL,
    -- 技术指标
    rsi_14          FLOAT,
    macd_dif        FLOAT,
    macd_dea        FLOAT,
    macd_histogram  FLOAT,
    bb_upper        FLOAT,
    bb_mid          FLOAT,
    bb_lower        FLOAT,
    bb_width        FLOAT,
    bb_position     FLOAT,    -- 价格在布林带的相对位置 0~1
    ma_5            FLOAT,
    ma_20           FLOAT,
    ma_60           FLOAT,
    kdj_k           FLOAT,
    kdj_d           FLOAT,
    kdj_j           FLOAT,
    volume_ratio    FLOAT,    -- 量比
    -- 资金面指标
    funding_rate    FLOAT,
    oi_usd          FLOAT,    -- 持仓量（美元）
    oi_change_pct   FLOAT,    -- 持仓量变化%
    long_short_ratio FLOAT,
    liquidation_1h  FLOAT,    -- 1小时爆仓额（USD）
    -- 情绪面
    fear_greed_index  INTEGER,
    llm_sentiment_avg FLOAT,  -- 过去2小时LLM情感均分
    narrative_heat    FLOAT,  -- 叙事热度
    -- 基本面
    btc_dominance   FLOAT,
    nvt_ratio       FLOAT,
    mvrv_ratio      FLOAT,
    -- 综合评分（PRD 5.1）
    score_technical   FLOAT,  -- 技术面子分
    score_funding     FLOAT,  -- 资金面子分
    score_sentiment   FLOAT,  -- 情绪面子分
    score_fundamental FLOAT,  -- 基本面子分
    composite_score   FLOAT,  -- 综合评分 0~100
    -- 矛盾检测
    contradiction_detected  BOOLEAN DEFAULT FALSE,
    contradiction_severity  VARCHAR(4),  -- 高|中|低
    UNIQUE (coin_id, ts)
);

CREATE INDEX IF NOT EXISTS idx_indicators_coin_ts ON indicators_snapshot (coin_id, ts DESC);

-- ─────────────────────────────────────────────────────
-- 4. 资金费率历史表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS funding_rate_history (
    id          BIGSERIAL PRIMARY KEY,
    coin_id     VARCHAR(16) NOT NULL,
    exchange    VARCHAR(32) NOT NULL,
    rate        FLOAT NOT NULL,
    ts          TIMESTAMPTZ NOT NULL,
    UNIQUE (coin_id, exchange, ts)
);

CREATE INDEX IF NOT EXISTS idx_funding_coin_ts ON funding_rate_history (coin_id, ts DESC);

-- ─────────────────────────────────────────────────────
-- 5. 交易信号表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS signals (
    id                      BIGSERIAL PRIMARY KEY,
    signal_uuid             UUID DEFAULT uuid_generate_v4() UNIQUE,
    coin_id                 VARCHAR(16) NOT NULL,
    signal_type             VARCHAR(20) NOT NULL, -- STRONG_BUY|BUY|HOLD|SELL|STRONG_SELL
    level                   VARCHAR(4) NOT NULL,  -- L0|L1|L2|L3|L4
    composite_score         FLOAT,
    score_technical         FLOAT,
    score_funding           FLOAT,
    score_sentiment         FLOAT,
    score_fundamental       FLOAT,
    trigger_indicators      JSONB DEFAULT '{}',   -- 触发此信号的指标值
    llm_reason              TEXT,                 -- AI分析理由
    llm_confidence          FLOAT,
    contradiction_detected  BOOLEAN DEFAULT FALSE,
    price_at_signal         DECIMAL(20, 8),
    stop_loss_suggestion    DECIMAL(20, 8),
    take_profit_suggestion  DECIMAL(20, 8),
    position_suggestion_pct FLOAT,               -- 建议仓位%
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    sent_at                 TIMESTAMPTZ,
    is_sent                 BOOLEAN DEFAULT FALSE
);

CREATE INDEX IF NOT EXISTS idx_signals_coin ON signals (coin_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signals_level ON signals (level, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_signals_unsent ON signals (is_sent, created_at) WHERE NOT is_sent;

-- ─────────────────────────────────────────────────────
-- 6. 用户反馈表（信号胜率计算基础）
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS user_feedback (
    id          BIGSERIAL PRIMARY KEY,
    signal_id   BIGINT REFERENCES signals(id) ON DELETE CASCADE,
    action      VARCHAR(24) NOT NULL, -- executed_long|executed_short|ignored|remind_later
    note        TEXT,
    pnl_pct     FLOAT,               -- 用户事后填写盈亏%
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

-- ─────────────────────────────────────────────────────
-- 7. 推送日志表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS push_log (
    id          BIGSERIAL PRIMARY KEY,
    signal_id   BIGINT REFERENCES signals(id),
    channel     VARCHAR(16) NOT NULL,  -- dingtalk|wechat
    status      VARCHAR(16) NOT NULL,  -- sent|failed|skipped
    response    JSONB,
    error_msg   TEXT,
    sent_at     TIMESTAMPTZ DEFAULT NOW()
);

-- ─────────────────────────────────────────────────────
-- 8. 用户策略配置表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS strategy_config (
    id                      BIGSERIAL PRIMARY KEY,
    name                    VARCHAR(64) NOT NULL DEFAULT 'default',
    is_active               BOOLEAN DEFAULT TRUE,
    -- 四维权重
    weight_technical        FLOAT DEFAULT 0.40,
    weight_funding          FLOAT DEFAULT 0.30,
    weight_sentiment        FLOAT DEFAULT 0.20,
    weight_fundamental      FLOAT DEFAULT 0.10,
    -- 信号阈值
    buy_threshold           FLOAT DEFAULT 25.0,
    sell_threshold          FLOAT DEFAULT 75.0,
    -- LLM配置
    llm_confidence_min      FLOAT DEFAULT 0.70,
    contradiction_discount  FLOAT DEFAULT 0.30,
    -- 推送配置
    push_min_level          VARCHAR(4) DEFAULT 'L1',
    daily_push_limit        INTEGER DEFAULT 20,
    quiet_start_hour        INTEGER DEFAULT 23,
    quiet_end_hour          INTEGER DEFAULT 7,
    -- 监控币种
    watched_coins           JSONB DEFAULT '["BTC","ETH","BNB","SOL","XRP"]',
    -- 指标阈值（覆盖全局默认值）
    custom_thresholds       JSONB DEFAULT '{}',
    -- 元数据
    created_at              TIMESTAMPTZ DEFAULT NOW(),
    updated_at              TIMESTAMPTZ DEFAULT NOW()
);

-- 插入默认配置
INSERT INTO strategy_config (name, is_active)
VALUES ('default', TRUE)
ON CONFLICT DO NOTHING;

-- ─────────────────────────────────────────────────────
-- 9. 叙事热点表（LLM场景C输出）
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS narrative_heat (
    id          BIGSERIAL PRIMARY KEY,
    tag         VARCHAR(64) NOT NULL,   -- AI板块|RWA|DeFi|MEME...
    heat        FLOAT NOT NULL,         -- 0~10
    trend       VARCHAR(16),            -- 上升|稳定|下降
    related_coins JSONB DEFAULT '[]',
    ts          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_narrative_ts ON narrative_heat (ts DESC);
CREATE INDEX IF NOT EXISTS idx_narrative_tag ON narrative_heat (tag, ts DESC);

-- ─────────────────────────────────────────────────────
-- 10. 爬虫状态监控表
-- ─────────────────────────────────────────────────────
CREATE TABLE IF NOT EXISTS crawler_status (
    id          BIGSERIAL PRIMARY KEY,
    source      VARCHAR(64) NOT NULL UNIQUE,
    last_success TIMESTAMPTZ,
    last_error  TIMESTAMPTZ,
    error_count INTEGER DEFAULT 0,
    status      VARCHAR(16) DEFAULT 'active', -- active|degraded|failed
    error_msg   TEXT,
    updated_at  TIMESTAMPTZ DEFAULT NOW()
);

-- 初始化爬虫状态
INSERT INTO crawler_status (source) VALUES
    ('feixiaohao_news'),
    ('feixiaohao_price'),
    ('coinglass_funding'),
    ('coinglass_liquidation'),
    ('alternative_fear_greed'),
    ('coingecko_dominance'),
    ('whale_alert'),
    ('glassnode')
ON CONFLICT (source) DO NOTHING;
