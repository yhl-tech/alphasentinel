"""
V3.1 升级回归测试
覆盖:评分引擎修复、regime判断、回测成本、纸面交易、风控熔断
运行: python -m pytest tests/test_v31.py -v
"""
import os
import sys
import json
import shutil
import asyncio
import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from indicators.calculator import TechnicalIndicators, IndicatorCalculator
from config.settings import settings


def make_df(n=200, trend=0.0, vol=0.01, seed=42, base=50000):
    rng = np.random.default_rng(seed)
    rets = rng.normal(trend, vol, n)
    close = base * np.exp(np.cumsum(rets))
    high = close * (1 + np.abs(rng.normal(0, 0.004, n)))
    low = close * (1 - np.abs(rng.normal(0, 0.004, n)))
    open_ = np.roll(close, 1); open_[0] = base
    idx = pd.date_range("2026-01-01", periods=n, freq="1h", tz="UTC")
    return pd.DataFrame({"open": open_, "high": high, "low": low,
                         "close": close, "volume": rng.uniform(100, 1000, n)}, index=idx)


class TestCalculatorV31:
    def test_macd_scale_invariance(self):
        """相同走势、不同币价 → 技术面评分一致"""
        df_big = make_df(base=100000, trend=0.001)
        df_small = df_big / 200000
        s_big, _ = TechnicalIndicators.score(TechnicalIndicators.calculate(df_big))
        s_small, _ = TechnicalIndicators.score(TechnicalIndicators.calculate(df_small))
        assert abs(s_big - s_small) < 1.0

    def test_contradiction_shrinks_toward_neutral(self):
        """矛盾折扣必须让信号变弱(向50收缩),不能让BUY更极端"""
        calc = IndicatorCalculator()
        tech = {"rsi_14": 15.0, "bb_position": 0.05, "current_price": 100.0,
                "ma_20": 105.0, "macd_hist_pct": -0.004, "regime": "range"}
        sent = {"fear_greed_index": 85, "fear_greed_source": "real", "llm_confidence": 0.9}
        b = calc.calculate_composite_score(dict(tech), {}, dict(sent), {}, 100.0)
        assert b.contradiction_detected
        w_t, w_s = settings.weight_technical, settings.weight_sentiment
        undiscounted = (b.technical * w_t + b.sentiment * w_s) / (w_t + w_s)
        assert abs(b.composite - 50) < abs(undiscounted - 50)

    def test_missing_dimensions_renormalize(self):
        """只有技术面数据时 composite == technical,而不是被中性50稀释"""
        calc = IndicatorCalculator()
        tech = {"rsi_14": 20.0, "bb_position": 0.1, "current_price": 100.0,
                "ma_20": 104.0, "macd_hist_pct": -0.003, "regime": "range"}
        b = calc.calculate_composite_score(dict(tech), {}, {"llm_confidence": 1.0}, {}, 100.0)
        assert abs(b.composite - b.technical) < 0.01
        assert not b.funding_available and not b.sentiment_available

    def test_estimated_funding_excluded(self):
        calc = IndicatorCalculator()
        tech = {"rsi_14": 50.0, "current_price": 100.0, "regime": "range"}
        b = calc.calculate_composite_score(
            dict(tech), {"funding_rate": 0.0001, "funding_rate_source": "estimated"},
            {"llm_confidence": 1.0}, {}, 100.0)
        assert not b.funding_available

    def test_funding_weight_renormalized(self):
        """只有费率(=0中性)时资金面应≈50(旧bug会是20)"""
        calc = IndicatorCalculator()
        tech = {"rsi_14": 50.0, "current_price": 100.0, "regime": "range"}
        b = calc.calculate_composite_score(
            dict(tech), {"funding_rate": 0.0, "funding_rate_source": "real"},
            {"llm_confidence": 1.0}, {}, 100.0)
        assert abs(b.funding - 50) < 0.01

    def test_regime_detection(self):
        r_trend = TechnicalIndicators.calculate(make_df(trend=0.004, vol=0.006, seed=7))
        r_range = TechnicalIndicators.calculate(make_df(trend=0.0, vol=0.008, seed=8))
        assert r_trend.get("regime") == "trend_up"
        assert r_range.get("regime") in ("range", "unknown")

    def test_trend_suppresses_counter_trend_buy(self):
        oversold = {"rsi_14": 20.0, "bb_position": 0.05, "current_price": 100.0,
                    "ma_20": 103.0, "macd_hist_pct": 0.002}
        s_range, _ = TechnicalIndicators.score({**oversold, "regime": "range"})
        s_trend, _ = TechnicalIndicators.score({**oversold, "regime": "trend_up"})
        assert s_trend > s_range + 5


class TestBacktestV31:
    def test_costs_reduce_returns(self):
        from backtest.engine import BacktestEngine, BacktestConfig
        df = make_df(n=1500, seed=1, vol=0.012)
        base = dict(start_date=df.index[0].to_pydatetime(),
                    end_date=df.index[-1].to_pydatetime(), coin_id="BTC")
        engine = BacktestEngine()
        with_cost = asyncio.run(engine.run(BacktestConfig(**base), df))
        no_cost = asyncio.run(engine.run(
            BacktestConfig(**base, fee_rate=0.0, slippage_rate=0.0), df))
        assert with_cost.total_costs_paid > 0
        assert no_cost.total_return_pct > with_cost.total_return_pct
        assert with_cost.regime_breakdown  # 必须有分层统计

    def test_train_test_split(self):
        from backtest.engine import train_test_split_dates
        from datetime import datetime, timezone
        s = datetime(2025, 1, 1, tzinfo=timezone.utc)
        e = datetime(2026, 1, 1, tzinfo=timezone.utc)
        (tr_s, tr_e), (te_s, te_e) = train_test_split_dates(s, e, 0.7)
        assert tr_s == s and te_e == e and tr_e == te_s


class TestExecutionV31:
    @pytest.fixture(autouse=True)
    def temp_data_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("ALPHASENTINEL_DATA_DIR", str(tmp_path))
        for m in list(sys.modules):
            if m.startswith("execution.paper_trader"):
                del sys.modules[m]
        yield

    def _signal(self, **kw):
        from signal_engine.synthesizer import TradeSignal
        defaults = dict(
            coin_id="BTC", signal_type="STRONG_BUY", level="L1", composite_score=20.0,
            score_technical=15, score_funding=30, score_sentiment=25, score_fundamental=50,
            trigger_indicators={"regime": "range"}, llm_reason="t", llm_confidence=0.9,
            contradiction_detected=False, price_at_signal=50000.0,
            stop_loss_suggestion=47500.0, take_profit_suggestion=55000.0,
            position_suggestion_pct=30.0)
        defaults.update(kw)
        return TradeSignal(**defaults)

    def test_position_cap_and_stop_loss(self):
        from execution.paper_trader import PaperTrader
        trader = PaperTrader(initial_capital=10000)
        r = trader.on_signal(self._signal())
        assert r["action"] == "open"
        # 信号建议30%,风控压到5%
        assert trader.state["positions"]["BTC"]["notional"] <= 10000 * 0.05 + 1
        assert trader.on_signal(self._signal()) is None  # 同向不加仓
        trader.on_price_tick({"BTC": 47000.0})
        assert "BTC" not in trader.state["positions"]  # 止损平仓

    def test_daily_loss_kill_switch(self):
        from execution.risk import RiskManager, RiskConfig
        rm = RiskManager(RiskConfig(max_daily_loss_pct=0.03), initial_capital=10000)
        rm.on_trade_closed(-350, 9650)
        ok, reason = rm.check_order("long", 100, 9650, 0)
        assert not ok

    def test_spot_no_short(self):
        from execution.risk import RiskManager, RiskConfig
        ok, _ = RiskManager(RiskConfig(), 10000).check_order("short", 100, 10000, 0)
        assert not ok

    def test_live_gate(self):
        """默认配置下 LiveTrader 必须拒绝实例化,build_trader 返回 None"""
        from execution.live_trader import LiveTrader, build_trader
        with pytest.raises(RuntimeError):
            LiveTrader()
        assert build_trader() is None
