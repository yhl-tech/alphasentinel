from pydantic import Field
from pydantic_settings import BaseSettings
from typing import Optional, List
import json


class Settings(BaseSettings):
    environment: str = Field("development", env="ENVIRONMENT")
    log_level: str = Field("INFO", env="LOG_LEVEL")

    database_url: str = Field(
        "postgresql+asyncpg://alpha:root@localhost:5432/alphasentinel",
        env="DATABASE_URL"
    )
    redis_url: str = Field("redis://localhost:6379/0", env="REDIS_URL")

    anthropic_api_key: Optional[str] = Field(None, env="ANTHROPIC_API_KEY")
    deepseek_api_key: Optional[str] = Field(None, env="DEEPSEEK_API_KEY")
    deepseek_base_url: str = Field("https://api.deepseek.com", env="DEEPSEEK_BASE_URL")

    primary_llm_model: str = "claude-3-5-sonnet-20241022"
    fast_llm_model: str = "deepseek-chat"
    llm_confidence_threshold: float = 0.70

    dingtalk_webhook: Optional[str] = Field(None, env="DINGTALK_WEBHOOK")
    dingtalk_secret: Optional[str] = Field(None, env="DINGTALK_SECRET")
    wechat_webhook: Optional[str] = Field(None, env="WECHAT_WEBHOOK")
    push_enabled: bool = Field(True, env="PUSH_ENABLED")
    push_min_level: str = Field("L1", env="PUSH_MIN_LEVEL")
    daily_push_limit: int = Field(20, env="DAILY_PUSH_LIMIT")
    quiet_start_hour: int = Field(23, env="QUIET_START_HOUR")
    quiet_end_hour: int = Field(7, env="QUIET_END_HOUR")

    coinglass_api_key: Optional[str] = Field(None, env="COINGLASS_API_KEY")
    whale_alert_api_key: Optional[str] = Field(None, env="WHALE_ALERT_API_KEY")
    coingecko_api_key: Optional[str] = Field(None, env="COINGECKO_API_KEY")
    glassnode_api_key: Optional[str] = Field(None, env="GLASSNODE_API_KEY")

    weight_technical: float = 0.40
    weight_funding: float = 0.30
    weight_sentiment: float = 0.20
    weight_fundamental: float = 0.10

    buy_threshold: float = 40.0        # composite ≤ 40 → BUY
    sell_threshold: float = 60.0       # composite ≥ 60 → SELL
    strong_buy_threshold: float = 32.0  # composite ≤ 32 → STRONG_BUY
    strong_sell_threshold: float = 68.0 # composite ≥ 68 → STRONG_SELL

    rsi_period: int = 14
    rsi_oversold: float = 30.0
    rsi_overbought: float = 70.0
    rsi_strong_oversold: float = 25.0
    rsi_strong_overbought: float = 75.0
    macd_fast: int = 12
    macd_slow: int = 26
    macd_signal: int = 9
    bb_period: int = 20
    bb_std: float = 2.0
    volume_ratio_threshold: float = 2.5

    funding_rate_buy_threshold: float = -0.001
    funding_rate_sell_threshold: float = 0.001
    funding_rate_extreme_buy: float = -0.003
    funding_rate_extreme_sell: float = 0.003
    whale_alert_threshold_btc: float = 500.0

    fear_greed_extreme_fear: int = 15
    fear_greed_extreme_greed: int = 85
    llm_sentiment_alert_threshold: float = 8.0

    nvt_oversold: float = 50.0
    nvt_overbought: float = 150.0
    mvrv_bottom: float = 1.0
    mvrv_top: float = 3.5

    flash_crash_pct_5min: float = -5.0
    liquidation_l0_threshold_usd: float = 5e8

    cooldown_l1_seconds: int = 7200
    cooldown_l2_seconds: int = 3600
    cooldown_l3_seconds: int = 1800

    contradiction_threshold: float = 30.0
    contradiction_discount: float = 0.30

    # ── V3.1: K线与市场状态（regime）───────────────────────────
    kline_interval: str = Field("1h", env="KLINE_INTERVAL")   # 1h | 4h | 1d
    adx_trend_threshold: float = 25.0      # ADX≥此值判定为趋势市
    trend_slope_min_pct: float = 0.3       # MA20近5根斜率的最小显著幅度%
    trend_mr_dampening: float = 0.5        # 趋势市中均值回归子项权重折减
    trend_bias_points: float = 10.0        # 趋势市中评分向趋势方向的偏置分

    # ── V3.1: 信号验证（事后统计用的假设成本）────────────────────
    assumed_roundtrip_cost_pct: float = 0.3   # 往返成本假设：0.3%

    # ── V3.1: 执行层 ────────────────────────────────────────────
    # off=只推送不执行（默认） | paper=纸面交易 | live=实盘（需双重确认）
    execution_mode: str = Field("off", env="EXECUTION_MODE")
    live_trading_confirm: str = Field("", env="LIVE_TRADING_CONFIRM")
    exec_exchange: str = Field("binance", env="EXEC_EXCHANGE")
    exec_exchange_api_key: Optional[str] = Field(None, env="EXEC_EXCHANGE_API_KEY")
    exec_exchange_api_secret: Optional[str] = Field(None, env="EXEC_EXCHANGE_API_SECRET")
    paper_initial_capital: float = Field(10000.0, env="PAPER_INITIAL_CAPITAL")
    exec_fee_rate: float = 0.001
    exec_slippage_rate: float = 0.0005
    exec_max_position_pct: float = 0.05    # 单笔仓位上限（刻意保守）
    exec_max_open_positions: int = 3
    exec_max_daily_loss_pct: float = 0.03  # 单日亏损熔断
    exec_max_total_drawdown_pct: float = 0.15  # 总回撤永久熔断
    exec_max_order_usd: float = 500.0
    exec_allow_short: bool = False         # 现货语义，默认禁止做空

    # ── V3.2: 市场扫描器 ────────────────────────────────────────
    scan_enabled: bool = Field(True, env="SCAN_ENABLED")
    scan_push_enabled: bool = Field(True, env="SCAN_PUSH_ENABLED")
    scan_min_volume_usd: float = 3_000_000       # 最小24h成交额(过滤流动性陷阱)
    scan_min_score: float = 55.0                 # 警报最低分
    scan_spike_24h_pct: float = 10.0             # 急涨/急跌:24h阈值
    scan_spike_1h_pct: float = 5.0               # 急涨/急跌:1h阈值
    scan_max_deep_checks: int = 8                # 急涨扫描每轮深查上限(控API频率)
    scan_breakout_prefilter_pct: float = 3.0     # 突破扫描入围:当日涨幅下限
    scan_max_breakout_checks: int = 40           # 突破扫描每轮K线请求上限
    scan_band_max: float = 0.25                  # 盘整带宽上限
    scan_breakout_vol_mult: float = 3.0          # 突破量能倍数
    scan_watchlist_ttl_days: int = 14            # 监控池TTL:无新异动自动移出
    # 新币生命周期(洗盘假设跟踪)
    scan_listing_track_days: int = 60            # 跟踪上市60天内的新币
    scan_listing_min_volume_usd: float = 1_000_000
    scan_listing_discover_per_run: int = 60      # 每轮最多探测多少个未知交易对的上市时间
    scan_washout_min_days: int = 20              # 洗盘窗口(用户假设:20~30天,窗口放宽到45)
    scan_washout_max_days: int = 45
    scan_washout_min_drawdown_pct: float = 25.0

    # ── V3.2.1: 面板访问令牌(留空=不鉴权,仅限本机使用;
    #    暴露到局域网/公网前必须设置)──────────────────────────
    dashboard_token: str = Field("", env="DASHBOARD_TOKEN")

    # !! 关键修复：用字符串存储，避免 pydantic-settings 的 JSON 解析 !!
    # 不要在 .env 里设置 DEFAULT_COINS，使用代码默认值即可
    _default_coins_internal: str = "BTC,ETH,BNB,SOL,XRP,ADA,AVAX,DOT,MATIC,LINK"

    @property
    def default_coins(self) -> List[str]:
        raw = self.model_config.get("_coins_override", self._default_coins_internal)
        return [c.strip().upper() for c in raw.split(",") if c.strip()]

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": False,
        "extra": "ignore",
    }


settings = Settings()
