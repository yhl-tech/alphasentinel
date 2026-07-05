"""
V3.2 市场扫描探测器测试
用合成数据构造「LAB式走势」(长横盘→放量突破)等场景验证探测逻辑。
运行: python -m pytest tests/test_scanner.py -v
"""
import os
import sys
import numpy as np
import pandas as pd
from datetime import datetime, timezone, timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from scanner.detectors import (
    detect_consolidation_breakout, detect_momentum_spike,
    analyze_new_listing, is_scannable_symbol,
)


def daily_df(closes, vol_base=1e6, vol_last_mult=1.0, seed=0):
    rng = np.random.default_rng(seed)
    closes = np.asarray(closes, dtype=float)
    n = len(closes)
    high = closes * (1 + np.abs(rng.normal(0, 0.01, n)))
    low = closes * (1 - np.abs(rng.normal(0, 0.01, n)))
    vol = np.full(n, vol_base) * rng.uniform(0.8, 1.2, n)
    vol[-1] = vol_base * vol_last_mult
    idx = pd.date_range(end="2026-07-01", periods=n, freq="1D", tz="UTC")
    return pd.DataFrame({"open": np.roll(closes, 1), "high": high, "low": low,
                         "close": closes, "volume": vol}, index=idx)


class TestSymbolFilter:
    def test_filters(self):
        assert is_scannable_symbol("LABUSDT")
        assert not is_scannable_symbol("BTCUSDC")      # 非USDT计价
        assert not is_scannable_symbol("USDCUSDT")     # 稳定币对
        assert not is_scannable_symbol("BTCUPUSDT")    # 杠杆代币
        assert not is_scannable_symbol("ETHBTC")


class TestBreakout:
    def test_lab_style_breakout_detected(self):
        """LAB式:0.10附近横盘40天,末日放量6倍突破到0.125"""
        closes = list(0.10 + np.random.default_rng(1).normal(0, 0.003, 45)) + [0.125]
        df = daily_df(closes, vol_last_mult=6.0)
        hit = detect_consolidation_breakout(df, "LABUSDT")
        assert hit is not None
        assert hit.detector == "breakout"
        assert hit.score > 55
        assert hit.details["consolidation_days"] in (20, 30)
        assert hit.volume_multiple >= 3

    def test_no_volume_no_hit(self):
        """突破但没放量 → 不触发(缩量假突破过滤)"""
        closes = list(0.10 + np.random.default_rng(1).normal(0, 0.003, 45)) + [0.125]
        df = daily_df(closes, vol_last_mult=1.2)
        assert detect_consolidation_breakout(df, "XUSDT") is None

    def test_wide_range_no_hit(self):
        """本来就大幅波动的币 → 不算横盘,不触发"""
        rng = np.random.default_rng(2)
        closes = list(10 * np.exp(np.cumsum(rng.normal(0, 0.06, 45)))) 
        closes.append(closes[-1] * 1.1)
        df = daily_df(closes, vol_last_mult=6.0)
        assert detect_consolidation_breakout(df, "YUSDT") is None

    def test_no_breakout_no_hit(self):
        """还在区间内 → 不触发"""
        closes = list(0.10 + np.random.default_rng(1).normal(0, 0.003, 46))
        df = daily_df(closes, vol_last_mult=6.0)
        assert detect_consolidation_breakout(df, "ZUSDT") is None


class TestSpike:
    def _df_1h(self, last_jump_pct=6.0, vol_mult=5.0):
        closes = [100.0] * 29 + [100.0 * (1 + last_jump_pct / 100)]
        n = len(closes)
        vol = [1e5] * (n - 1) + [1e5 * vol_mult]
        idx = pd.date_range(end="2026-07-01", periods=n, freq="1h", tz="UTC")
        c = np.array(closes)
        return pd.DataFrame({"open": np.roll(c, 1), "high": c * 1.002, "low": c * 0.998,
                             "close": c, "volume": vol}, index=idx)

    def test_24h_spike(self):
        hit = detect_momentum_spike("LABUSDT", 133.2, 2.2e8, self._df_1h())
        assert hit and hit.detector == "spike_up" and hit.score > 55

    def test_dump_detected_as_spike_down(self):
        hit = detect_momentum_spike("XUSDT", -18.0, 1e7, self._df_1h(last_jump_pct=-6))
        assert hit and hit.detector == "spike_down"

    def test_low_liquidity_filtered(self):
        """成交额太小 → 直接过滤(流动性陷阱)"""
        assert detect_momentum_spike("TINYUSDT", 40.0, 200_000) is None

    def test_below_threshold(self):
        assert detect_momentum_spike("BTCUSDT", 3.0, 1e10) is None


class TestListing:
    def _lifecycle_df(self, recovered=True):
        """上市30天:冲高10 → 洗盘到4(-60%) → (可选)放量收复"""
        path = list(np.linspace(5, 10, 5))            # 上冲
        path += list(np.linspace(10, 4, 15))          # 洗盘
        if recovered:
            path += list(np.linspace(4, 4.5, 8)) + [5.6, 6.2]  # 回升,末日创10日新高
        else:
            path += list(np.linspace(4, 4.2, 10))
        return daily_df(path, vol_last_mult=4.0 if recovered else 1.0, seed=3)

    def test_recovery_hit(self):
        listed = datetime.now(timezone.utc) - timedelta(days=30)
        info = analyze_new_listing(self._lifecycle_df(True), "NEWUSDT", listed)
        assert info["phase"] == "recovery"
        assert info["hit"] is not None
        assert info["hit"].detector == "listing_recovery"
        assert info["drawdown_from_high_pct"] >= 25

    def test_washout_phase_no_hit(self):
        listed = datetime.now(timezone.utc) - timedelta(days=30)
        info = analyze_new_listing(self._lifecycle_df(False), "NEWUSDT", listed)
        assert info["phase"] == "washout"
        assert info["hit"] is None

    def test_outside_window_no_hit(self):
        """上市仅10天,即使形态满足也不触发(还没到假设窗口)"""
        listed = datetime.now(timezone.utc) - timedelta(days=10)
        info = analyze_new_listing(self._lifecycle_df(True), "NEWUSDT", listed)
        assert info["hit"] is None

    def test_mature_phase(self):
        listed = datetime.now(timezone.utc) - timedelta(days=90)
        info = analyze_new_listing(self._lifecycle_df(True), "OLDUSDT", listed)
        assert info["phase"] == "mature"
