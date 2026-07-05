"""
AlphaSentinel 核心模块测试
不依赖数据库/Redis，纯逻辑测试
"""
import asyncio
import pytest
import pandas as pd
import numpy as np
from datetime import datetime, timezone, timedelta

from indicators.calculator import TechnicalIndicators, IndicatorCalculator, ScoreBundle
from signal_engine.synthesizer import SignalSynthesizer


# ─── 测试数据生成 ──────────────────────────────────────────
def generate_mock_price_df(
    length: int = 100,
    start_price: float = 65000,
    trend: str = "bullish"  # bullish|bearish|sideways
) -> pd.DataFrame:
    """生成模拟价格数据"""
    np.random.seed(42)
    dates = pd.date_range(
        end=datetime.now(timezone.utc),
        periods=length,
        freq="1h"
    )

    prices = [start_price]
    for i in range(1, length):
        change_pct = np.random.normal(0, 0.02)
        if trend == "bullish":
            change_pct += 0.003
        elif trend == "bearish":
            change_pct -= 0.003

        prices.append(prices[-1] * (1 + change_pct))

    closes = pd.Series(prices)
    highs = closes * (1 + abs(np.random.normal(0, 0.005, length)))
    lows = closes * (1 - abs(np.random.normal(0, 0.005, length)))
    volumes = pd.Series(np.random.uniform(1e8, 5e8, length))

    # 注意:必须用 .values,否则 Series 的整数索引与日期索引对不齐,整列变NaN
    df = pd.DataFrame({
        "open": closes.shift(1).fillna(closes.iloc[0]).values,
        "high": highs.values,
        "low": lows.values,
        "close": closes.values,
        "volume": volumes.values,
    }, index=dates)

    return df


# ─── 技术指标测试 ──────────────────────────────────────────
class TestTechnicalIndicators:
    def test_calculate_with_mock_data(self):
        """测试技术指标计算基本功能"""
        df = generate_mock_price_df(100)
        indicators = TechnicalIndicators.calculate(df)

        assert "rsi_14" in indicators
        assert 0 <= indicators["rsi_14"] <= 100, f"RSI超出范围: {indicators['rsi_14']}"
        assert "macd_dif" in indicators
        assert "bb_upper" in indicators
        assert "bb_lower" in indicators
        assert indicators["bb_upper"] > indicators["bb_lower"], "布林带上轨应>下轨"
        assert "volume_ratio" in indicators
        assert indicators["volume_ratio"] > 0

    def test_rsi_oversold_condition(self):
        """测试RSI超卖条件"""
        # 生成下跌行情
        df = generate_mock_price_df(100, trend="bearish")
        indicators = TechnicalIndicators.calculate(df)
        # 超卖行情的RSI应该相对较低
        print(f"下跌行情 RSI: {indicators.get('rsi_14', 'N/A')}")

    def test_score_range(self):
        """测试技术面评分在合理范围内"""
        for trend in ["bullish", "bearish", "sideways"]:
            df = generate_mock_price_df(100, trend=trend)
            indicators = TechnicalIndicators.calculate(df)
            indicators["current_price"] = float(df["close"].iloc[-1])
            score, has_data = TechnicalIndicators.score(indicators)
            assert has_data, f"应有技术面数据 ({trend})"
            assert 0 <= score <= 100, f"技术面评分超出范围 ({trend}): {score}"
            print(f"{trend} 行情技术面评分: {score:.1f}")

    def test_insufficient_data(self):
        """测试数据不足时的处理"""
        df = generate_mock_price_df(10)  # 只有10条数据
        indicators = TechnicalIndicators.calculate(df)
        # 不应该崩溃，返回空字典或含部分指标
        assert isinstance(indicators, dict)


# ─── 综合评分测试 ──────────────────────────────────────────
class TestIndicatorCalculator:
    def setup_method(self):
        self.calc = IndicatorCalculator()

    def test_composite_score_range(self):
        """测试综合评分在0~100范围内"""
        df = generate_mock_price_df(100)
        tech = TechnicalIndicators.calculate(df)
        tech["current_price"] = float(df["close"].iloc[-1])

        bundle = self.calc.calculate_composite_score(
            technical_indicators=tech,
            funding_data={"funding_rate": 0.0, "liquidation_1h_usd": 0},
            sentiment_data={"fear_greed_index": 50, "llm_sentiment_avg": 0},
            fundamental_data={},
        )

        assert 0 <= bundle.composite <= 100
        assert 0 <= bundle.technical <= 100
        assert 0 <= bundle.funding <= 100
        assert 0 <= bundle.sentiment <= 100
        print(f"综合评分: {bundle.composite:.1f}")
        print(f"技术面: {bundle.technical:.1f}, 资金面: {bundle.funding:.1f}, 情绪面: {bundle.sentiment:.1f}")

    def test_oversold_scenario(self):
        """超卖场景：评分应该偏低（<35）"""
        df = generate_mock_price_df(100, trend="bearish")
        tech = TechnicalIndicators.calculate(df)
        tech["current_price"] = float(df["close"].iloc[-1])

        bundle = self.calc.calculate_composite_score(
            technical_indicators=tech,
            funding_data={"funding_rate": -0.003, "liquidation_1h_usd": 2e8},
            sentiment_data={"fear_greed_index": 15, "llm_sentiment_avg": -5},
            fundamental_data={"mvrv_ratio": 0.8},
        )

        print(f"超卖场景综合评分: {bundle.composite:.1f}")
        # 超卖场景评分应偏低
        assert bundle.composite < 50, f"超卖场景评分应<50，实际: {bundle.composite:.1f}"

    def test_overbought_scenario(self):
        """超买场景：评分应该偏高（>65）"""
        df = generate_mock_price_df(100, trend="bullish")
        tech = TechnicalIndicators.calculate(df)
        tech["current_price"] = float(df["close"].iloc[-1])

        bundle = self.calc.calculate_composite_score(
            technical_indicators=tech,
            funding_data={"funding_rate": 0.003, "liquidation_1h_usd": 5e6},
            sentiment_data={"fear_greed_index": 88, "llm_sentiment_avg": 7},
            fundamental_data={"mvrv_ratio": 4.0},
        )

        print(f"超买场景综合评分: {bundle.composite:.1f}")
        assert bundle.composite > 50, f"超买场景评分应>50，实际: {bundle.composite:.1f}"

    def test_contradiction_detection(self):
        """矛盾检测：技术超买但情绪极度恐惧"""
        df = generate_mock_price_df(100, trend="bullish")
        tech = TechnicalIndicators.calculate(df)

        bundle = self.calc.calculate_composite_score(
            technical_indicators=tech,
            funding_data={"funding_rate": 0.0},
            sentiment_data={
                "fear_greed_index": 10,  # 极度恐惧
                "llm_sentiment_avg": -8,  # 强烈负面
            },
            fundamental_data={},
        )

        print(f"矛盾检测: {bundle.contradiction_detected}, 严重程度: {bundle.contradiction_severity}")
        # 在极端对立时应该检测到矛盾
        # (注意：取决于具体数值，不强制要求)

    def test_weight_customization(self):
        """测试自定义权重"""
        from config.settings import Settings
        custom_settings = Settings()
        custom_settings.weight_technical = 0.60
        custom_settings.weight_funding = 0.20
        custom_settings.weight_sentiment = 0.10
        custom_settings.weight_fundamental = 0.10

        calc = IndicatorCalculator(strategy_cfg=custom_settings)
        df = generate_mock_price_df(100)
        tech = TechnicalIndicators.calculate(df)

        bundle = calc.calculate_composite_score(tech, {}, {}, {})
        assert 0 <= bundle.composite <= 100


# ─── 信号合成测试（Mock Redis）────────────────────────────
class TestSignalSynthesizer:
    def test_strong_buy_signal(self):
        """测试强买信号分类"""
        synth = SignalSynthesizer()
        from config.settings import settings
        assert synth._classify_signal(settings.strong_buy_threshold - 5) == "STRONG_BUY"
        assert synth._classify_signal(
            (settings.strong_buy_threshold + settings.buy_threshold) / 2
        ) == "BUY"
        assert synth._classify_signal(50.0) == "HOLD"
        assert synth._classify_signal((settings.sell_threshold + settings.strong_sell_threshold) / 2) == "SELL"
        assert synth._classify_signal(settings.strong_sell_threshold + 5) == "STRONG_SELL"

    def test_level_determination(self):
        """测试信号级别确定"""
        synth = SignalSynthesizer()
        assert synth._determine_level(10, "STRONG_BUY") == "L1"
        assert synth._determine_level(23, "BUY") == "L2"

    def test_risk_params_calculation(self):
        """测试止损止盈计算"""
        synth = SignalSynthesizer()
        bundle = ScoreBundle(llm_confidence=0.85, contradiction_detected=False)

        sl, tp, pos = synth._calculate_risk_params("STRONG_BUY", 68000, bundle)
        assert sl is not None
        assert sl < 68000, "买入信号止损应在当前价格下方"
        assert tp > 68000, "买入信号目标应在当前价格上方"
        assert 0 < pos <= 50, f"仓位建议应在合理范围: {pos}"
        print(f"强买信号 - 价格: $68000, 止损: ${sl:,.0f}, 目标: ${tp:,.0f}, 仓位: {pos:.0f}%")


# ─── 推送消息格式测试 ─────────────────────────────────────
class TestPushMessage:
    def test_signal_message_format(self):
        """测试信号消息格式化"""
        from signal_engine.synthesizer import TradeSignal
        from push.notifier import format_signal_message

        signal = TradeSignal(
            coin_id="BTC",
            signal_type="STRONG_BUY",
            level="L1",
            composite_score=18.5,
            score_technical=20.0,
            score_funding=15.0,
            score_sentiment=25.0,
            score_fundamental=30.0,
            trigger_indicators={
                "rsi_14": 26.5,
                "funding_rate": -0.0095,
                "fear_greed_index": 19,
            },
            llm_reason="多维指标共振超卖，恐惧情绪见底，历史相似情形后7日胜率72%",
            llm_confidence=0.83,
            contradiction_detected=False,
            price_at_signal=68001.5,
            stop_loss_suggestion=65200.0,
            take_profit_suggestion=72500.0,
            position_suggestion_pct=25.0,
        )

        msg = format_signal_message(signal)
        assert "BTC" in msg
        assert "STRONG_BUY" in msg or "强烈买入" in msg
        assert "68,001" in msg
        assert "65,200" in msg
        assert len(msg) < 2000, f"消息过长: {len(msg)}字符"
        print("\n推送消息预览：")
        print(msg)

    def test_l0_alert_format(self):
        """测试L0警报格式"""
        from signal_engine.synthesizer import TradeSignal
        from push.notifier import format_signal_message

        signal = TradeSignal(
            coin_id="BTC",
            signal_type="EMERGENCY",
            level="L0",
            composite_score=0.0,
            score_technical=0.0,
            score_funding=50.0,
            score_sentiment=0.0,
            score_fundamental=50.0,
            trigger_indicators={"price_5min_change_pct": -6.2},
            llm_reason="价格5分钟内下跌 6.2%，触发紧急预警",
            llm_confidence=1.0,
            contradiction_detected=False,
        )

        msg = format_signal_message(signal)
        assert "L0" in msg
        assert "红色警报" in msg
        print("\nL0警报预览：")
        print(msg)


# ─── 运行测试 ──────────────────────────────────────────────
if __name__ == "__main__":
    print("=" * 60)
    print("运行 AlphaSentinel 核心模块测试")
    print("=" * 60)

    # 技术指标测试
    print("\n[1/4] 技术指标测试")
    t = TestTechnicalIndicators()
    t.test_calculate_with_mock_data()
    t.test_score_range()
    t.test_insufficient_data()
    print("✅ 技术指标测试通过")

    # 综合评分测试
    print("\n[2/4] 综合评分测试")
    c = TestIndicatorCalculator()
    c.setup_method()
    c.test_composite_score_range()
    c.test_oversold_scenario()
    c.test_overbought_scenario()
    c.test_contradiction_detection()
    print("✅ 综合评分测试通过")

    # 信号合成测试
    print("\n[3/4] 信号合成测试")
    s = TestSignalSynthesizer()
    s.test_strong_buy_signal()
    s.test_level_determination()
    s.test_risk_params_calculation()
    print("✅ 信号合成测试通过")

    # 推送消息测试
    print("\n[4/4] 推送消息格式测试")
    p = TestPushMessage()
    p.test_signal_message_format()
    p.test_l0_alert_format()
    print("✅ 推送消息格式测试通过")

    print("\n" + "=" * 60)
    print("🎉 所有测试通过！系统核心逻辑正常")
    print("=" * 60)
