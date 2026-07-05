"""
市场异动探测器（V3.2）
三个探测器都是纯函数（DataFrame 进、ScanHit 出），便于回测与单元测试。

⚠️ 设计原则:探测器发现的是「值得关注的异动」,不是买入建议。
小市值币的横盘拉升多数由资金主导,追高风险极大;
每个警报都会被事后验证(24h/72h/7d),用统计数据检验每类模式是否真有价值。
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional
import pandas as pd
import numpy as np


@dataclass
class ScanHit:
    detector: str            # breakout | spike_up | spike_down | listing_recovery
    symbol: str
    score: float             # 0~100 异动强度
    price: float
    change_24h_pct: Optional[float] = None
    volume_multiple: Optional[float] = None
    details: dict = field(default_factory=dict)
    summary: str = ""        # 一句话人类可读描述


STABLE_BASES = {"USDC", "FDUSD", "TUSD", "DAI", "USDP", "EUR", "EURI", "AEUR", "USD1", "USDE", "BUSD", "XUSD"}
LEVERAGED_SUFFIX = ("UPUSDT", "DOWNUSDT", "BULLUSDT", "BEARUSDT")


def is_scannable_symbol(symbol: str) -> bool:
    """过滤:只扫 USDT 现货对,排除稳定币对和杠杆代币"""
    if not symbol.endswith("USDT"):
        return False
    if symbol.endswith(LEVERAGED_SUFFIX):
        return False
    base = symbol[:-4]
    return base not in STABLE_BASES


# ═══════════════════════════════════════════════════════════
# ① 横盘突破:长期窄幅盘整 + 放量突破区间上沿
# ═══════════════════════════════════════════════════════════

def detect_consolidation_breakout(
    df_daily: pd.DataFrame,
    symbol: str,
    windows: tuple = (20, 30, 60),
    band_max: float = 0.25,        # 盘整带宽上限:(高-低)/中位收盘 ≤ 25%
    breakout_buffer: float = 0.01, # 收盘需高于区间上沿 1%
    vol_mult_min: float = 3.0,     # 当日量 ≥ 3×盘整期均量
) -> Optional[ScanHit]:
    """
    df_daily: 日线K线(open/high/low/close/volume),时间正序,最后一行为最新(可以是未收盘)。
    在多个盘整窗口中取「最紧且最长」的命中。
    """
    if df_daily is None or len(df_daily) < min(windows) + 2:
        return None

    close = df_daily["close"].astype(float)
    high = df_daily["high"].astype(float)
    low = df_daily["low"].astype(float)
    vol = df_daily["volume"].astype(float)
    last_close = float(close.iloc[-1])
    last_vol = float(vol.iloc[-1])

    best = None
    for w in windows:
        if len(df_daily) < w + 2:
            continue
        # 盘整窗口:排除最新一根(它是候选突破棒)
        win_high = float(high.iloc[-(w + 1):-1].max())
        win_low = float(low.iloc[-(w + 1):-1].min())
        med = float(close.iloc[-(w + 1):-1].median())
        if med <= 0:
            continue
        band = (win_high - win_low) / med
        if band > band_max:
            continue                                   # 不够"横"
        if last_close < win_high * (1 + breakout_buffer):
            continue                                   # 没突破
        avg_vol = float(vol.iloc[-(w + 1):-1].mean())
        vm = last_vol / avg_vol if avg_vol > 0 else 0
        if vm < vol_mult_min:
            continue                                   # 没放量

        breakout_pct = (last_close - win_high) / win_high * 100
        # 评分:紧密度40 + 时长20 + 量能25 + 突破幅度15
        tight = max(0.0, 1 - band / band_max)          # 越窄越高
        dur = min(1.0, w / 60)
        volp = min(1.0, (vm - vol_mult_min) / 7 + 0.3)
        brk = min(1.0, breakout_pct / 15)
        score = round(40 * tight + 20 * dur + 25 * volp + 15 * brk, 1)

        hit = ScanHit(
            detector="breakout", symbol=symbol, score=score, price=last_close,
            volume_multiple=round(vm, 1),
            details={
                "consolidation_days": w,
                "band_pct": round(band * 100, 1),
                "range_high": win_high, "range_low": win_low,
                "breakout_pct": round(breakout_pct, 2),
            },
            summary=(f"横盘{w}天(带宽{band*100:.0f}%)后放量{vm:.1f}倍突破区间上沿,"
                     f"突破幅度{breakout_pct:.1f}%"),
        )
        if best is None or hit.score > best.score:
            best = hit
    return best


# ═══════════════════════════════════════════════════════════
# ② 急涨/急跌:24h 或 1h 涨跌幅超阈值 + 量能异常
# ═══════════════════════════════════════════════════════════

def detect_momentum_spike(
    symbol: str,
    change_24h_pct: float,
    quote_volume_usd: float,
    df_1h: Optional[pd.DataFrame] = None,
    spike_24h_pct: float = 10.0,
    spike_1h_pct: float = 5.0,
    min_volume_usd: float = 3_000_000,
) -> Optional[ScanHit]:
    """
    change_24h_pct / quote_volume_usd 来自 24hr ticker(一次拿全市场,零成本);
    df_1h 可选:提供时叠加 1h 加速度与量能倍数,提升评分精度。
    """
    if quote_volume_usd < min_volume_usd:
        return None

    change_1h = None
    vol_mult = None
    if df_1h is not None and len(df_1h) >= 25:
        c = df_1h["close"].astype(float)
        v = df_1h["volume"].astype(float)
        if float(c.iloc[-2]) > 0:
            change_1h = (float(c.iloc[-1]) - float(c.iloc[-2])) / float(c.iloc[-2]) * 100
        base_v = float(v.iloc[-25:-1].mean())
        if base_v > 0:
            vol_mult = float(v.iloc[-1]) / base_v

    hit_24h = abs(change_24h_pct) >= spike_24h_pct
    hit_1h = change_1h is not None and abs(change_1h) >= spike_1h_pct
    if not (hit_24h or hit_1h):
        return None

    direction = "spike_up" if change_24h_pct >= 0 else "spike_down"
    mag = min(1.0, abs(change_24h_pct) / 50)
    accel = min(1.0, abs(change_1h or 0) / 15)
    volp = min(1.0, (vol_mult or 1) / 8)
    liq = min(1.0, np.log10(max(quote_volume_usd, 1)) / 9)   # 流动性越好越可信
    score = round(45 * mag + 25 * accel + 20 * volp + 10 * liq, 1)

    parts = [f"24h {'+' if change_24h_pct>=0 else ''}{change_24h_pct:.1f}%"]
    if change_1h is not None:
        parts.append(f"近1h {'+' if change_1h>=0 else ''}{change_1h:.1f}%")
    if vol_mult:
        parts.append(f"量能{vol_mult:.1f}倍")
    return ScanHit(
        detector=direction, symbol=symbol, score=score,
        price=0.0,  # 由调用方填充
        change_24h_pct=round(change_24h_pct, 2),
        volume_multiple=round(vol_mult, 1) if vol_mult else None,
        details={"change_1h_pct": round(change_1h, 2) if change_1h is not None else None,
                 "quote_volume_usd": quote_volume_usd},
        summary=" · ".join(parts),
    )


# ═══════════════════════════════════════════════════════════
# ③ 新币生命周期:上市 → 洗盘 → 回升确认(假设跟踪)
# ═══════════════════════════════════════════════════════════

def analyze_new_listing(
    df_daily: pd.DataFrame,
    symbol: str,
    listed_at: datetime,
    now: Optional[datetime] = None,
    washout_min_days: int = 20,
    washout_max_days: int = 45,
    min_drawdown_pct: float = 25.0,   # 从上市高点至少回撤这么多才算"洗过盘"
    recovery_vol_mult: float = 2.0,
) -> dict:
    """
    返回生命周期状态;当处于洗盘窗口且出现「回升确认」时附带 ScanHit。

    ⚠️ 「上市20-30天洗盘后拉升」是待验证假设,不是已证实规律。
    本函数对每个新币无条件记录阶段数据,系统会统计该模式的真实事后收益,
    让数据来回答这个规律是否存在。
    """
    now = now or datetime.now(timezone.utc)
    age_days = (now - listed_at).days
    out = {"symbol": symbol, "age_days": age_days, "phase": "initial", "hit": None}
    if df_daily is None or len(df_daily) < 3:
        return out

    close = df_daily["close"].astype(float)
    high = df_daily["high"].astype(float)
    low = df_daily["low"].astype(float)
    vol = df_daily["volume"].astype(float)

    listing_high = float(high.max())
    hi_idx = int(np.argmax(high.values))
    low_after_high = float(low.iloc[hi_idx:].min()) if hi_idx < len(df_daily) else float(low.min())
    drawdown_pct = (listing_high - low_after_high) / listing_high * 100 if listing_high > 0 else 0
    last_close = float(close.iloc[-1])
    out.update({
        "listing_high": listing_high,
        "low_after_high": low_after_high,
        "drawdown_from_high_pct": round(drawdown_pct, 1),
        "recovery_from_low_pct": round((last_close - low_after_high) / low_after_high * 100, 1) if low_after_high > 0 else 0,
    })

    if age_days <= 3:
        out["phase"] = "initial"
    elif age_days <= washout_max_days:
        out["phase"] = "washout" if drawdown_pct >= min_drawdown_pct else "ranging"
    else:
        out["phase"] = "mature"

    # 回升确认:处于洗盘窗口 + 已洗过盘 + 收盘创10日新高 + 放量
    in_window = washout_min_days <= age_days <= washout_max_days
    if in_window and drawdown_pct >= min_drawdown_pct and len(df_daily) >= 12:
        ten_day_high = float(close.iloc[-11:-1].max())
        avg_vol = float(vol.iloc[-11:-1].mean())
        vm = float(vol.iloc[-1]) / avg_vol if avg_vol > 0 else 0
        if last_close > ten_day_high and vm >= recovery_vol_mult:
            recov = out["recovery_from_low_pct"]
            score = round(min(100,
                40 * min(1, drawdown_pct / 60)          # 洗得深
                + 30 * min(1, vm / 6)                   # 放量
                + 30 * min(1, recov / 50)), 1)          # 已收复幅度
            out["phase"] = "recovery"
            out["hit"] = ScanHit(
                detector="listing_recovery", symbol=symbol, score=score, price=last_close,
                volume_multiple=round(vm, 1),
                details={"age_days": age_days, "drawdown_pct": round(drawdown_pct, 1),
                         "recovery_pct": recov},
                summary=(f"上市{age_days}天:高点回撤{drawdown_pct:.0f}%后,"
                         f"放量{vm:.1f}倍收复10日新高(已反弹{recov:.0f}%)——洗盘回升假设触发"),
            )
    return out
