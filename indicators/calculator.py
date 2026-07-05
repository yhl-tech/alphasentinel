"""
四维指标计算引擎 V3.1
PRD V3.0 第5章「量化指标体系」+ 2026-07 重构

本次重构修复的问题（详见 README_UPGRADE.md）：
1. MACD 归一化改为尺度不变（除以价格），不再随币价大小饱和/失效
2. 矛盾折扣改为「向中性50收缩」，修复了原实现让 BUY 信号反而变强的方向性 bug
3. 所有子评分器在数据缺失时对权重重新归一化，占位数据不再冒充真实数据
4. 综合评分对「整个维度缺失」也做权重归一化（缺资金面就重新分配权重，
   而不是用中性50稀释）
5. 新增市场状态（regime）判断：趋势市抑制均值回归信号，避免逆势接飞刀
6. 移除了恒为50分却占权重的成交量子项（纯稀释），量比仍计算并入库
"""
from dataclasses import dataclass, field
from typing import Optional
import pandas as pd
import numpy as np
from loguru import logger

from config.settings import settings


@dataclass
class ScoreBundle:
    """四维评分数据包"""
    # 子维度评分（0~100）
    technical: float = 50.0
    funding: float = 50.0
    sentiment: float = 50.0
    fundamental: float = 50.0
    # 各维度是否有真实数据（用于权重归一化与推送说明）
    technical_available: bool = False
    funding_available: bool = False
    sentiment_available: bool = False
    fundamental_available: bool = False
    # 综合评分
    composite: float = 50.0
    # 市场状态：trend_up | trend_down | range | unknown
    regime: str = "unknown"
    adx: Optional[float] = None
    # 矛盾检测结果
    contradiction_detected: bool = False
    contradiction_severity: str = ""  # 高|中|低
    # LLM置信度（来自情感分析）
    llm_confidence: float = 1.0
    # 原始指标值（用于推送模板）
    raw: dict = field(default_factory=dict)


# ═══════════════════════════════════════════════════════════════
# 通用小工具
# ═══════════════════════════════════════════════════════════════

def _weighted_average(items: list[tuple[float, float]], default: float = 50.0) -> float:
    """
    加权平均，自动对实际存在的权重归一化。
    items: [(score, weight), ...]，score 为 None 的项应在调用前过滤掉。
    """
    valid = [(s, w) for s, w in items if s is not None and w > 0]
    if not valid:
        return default
    total_w = sum(w for _, w in valid)
    return sum(s * w for s, w in valid) / total_w


def _clip(v: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, v))


# ═══════════════════════════════════════════════════════════════
# 技术指标
# ═══════════════════════════════════════════════════════════════

class TechnicalIndicators:
    """
    技术指标计算（PRD 5.2 + V3.1 regime 扩展）
    要求输入为真实 OHLCV K线（建议 1h/4h/1d），不要用价格快照拼的伪K线。
    """

    @staticmethod
    def calculate(df: pd.DataFrame, settings_obj=None) -> dict:
        """
        计算全套技术指标。
        df: 包含 open/high/low/close/volume 列的DataFrame，时间戳为索引。
        返回：最新一行的指标值字典。
        """
        if df is None or len(df) < 5:
            logger.warning("价格数据不足5条，无法计算技术指标")
            return {}
        if len(df) < 30:
            logger.debug(f"价格数据{len(df)}条，将计算可用指标（RSI需14条，MACD需26条，ADX需28条）")

        cfg = settings_obj or settings
        result = TechnicalIndicators._manual_calculate(df, cfg)

        # regime 判断（趋势/震荡）
        result.update(TechnicalIndicators._detect_regime(df, result, cfg))
        return result

    # ── 手动计算（不再依赖 pandas-ta，行为可控、回测/实盘一致）─────────
    @staticmethod
    def _manual_calculate(df: pd.DataFrame, cfg) -> dict:
        result = {}
        close = df["close"].astype(float)
        high = df["high"].astype(float) if "high" in df.columns else close
        low = df["low"].astype(float) if "low" in df.columns else close
        curr_close = float(close.iloc[-1])
        result["current_price"] = curr_close

        # RSI（Wilder 平滑）
        try:
            delta = close.diff()
            gain = delta.clip(lower=0).ewm(alpha=1 / cfg.rsi_period, adjust=False).mean()
            loss = (-delta.clip(upper=0)).ewm(alpha=1 / cfg.rsi_period, adjust=False).mean()
            rs = gain / loss.replace(0, np.nan)
            rsi = 100 - (100 / (1 + rs))
            v = rsi.iloc[-1]
            if pd.isna(v):
                # 单边行情：loss=0且gain>0 → 100；gain=0且loss>0 → 0；否则中性
                g, lo = float(gain.iloc[-1]), float(loss.iloc[-1])
                v = 100.0 if (g > 0 and lo == 0) else (0.0 if (lo > 0 and g == 0) else 50.0)
            result["rsi_14"] = float(v)
        except Exception as e:
            logger.debug(f"RSI计算失败: {e}")

        # MACD
        try:
            ema_fast = close.ewm(span=cfg.macd_fast, adjust=False).mean()
            ema_slow = close.ewm(span=cfg.macd_slow, adjust=False).mean()
            macd_line = ema_fast - ema_slow
            signal_line = macd_line.ewm(span=cfg.macd_signal, adjust=False).mean()
            hist = macd_line - signal_line
            result["macd_dif"] = float(macd_line.iloc[-1])
            result["macd_dea"] = float(signal_line.iloc[-1])
            result["macd_histogram"] = float(hist.iloc[-1])
            # V3.1 尺度不变版本：柱值 / 价格（百分比动能），供评分使用
            result["macd_hist_pct"] = float(hist.iloc[-1]) / curr_close if curr_close > 0 else 0.0
            if len(hist) >= 2:
                prev_h, curr_h = float(hist.iloc[-2]), float(hist.iloc[-1])
                result["macd_golden_cross"] = prev_h < 0 < curr_h
                result["macd_death_cross"] = prev_h > 0 > curr_h
        except Exception as e:
            logger.debug(f"MACD计算失败: {e}")

        # 布林带
        try:
            ma20 = close.rolling(window=cfg.bb_period).mean()
            std20 = close.rolling(window=cfg.bb_period).std()
            u = float((ma20 + cfg.bb_std * std20).iloc[-1])
            m = float(ma20.iloc[-1])
            l = float((ma20 - cfg.bb_std * std20).iloc[-1])
            if pd.notna(m):
                result.update({
                    "bb_upper": u, "bb_mid": m, "bb_lower": l,
                    "bb_width": (u - l) / m if m > 0 else 0,
                    "bb_position": (curr_close - l) / (u - l) if (u - l) > 0 else 0.5,
                })
        except Exception as e:
            logger.debug(f"布林带计算失败: {e}")

        # 均线
        for period in [5, 20, 60]:
            if len(close) >= period:
                result[f"ma_{period}"] = float(close.rolling(window=period).mean().iloc[-1])

        # KDJ（随机指标）
        try:
            n = 9
            low_n = low.rolling(n).min()
            high_n = high.rolling(n).max()
            rsv = (close - low_n) / (high_n - low_n).replace(0, np.nan) * 100
            k = rsv.ewm(com=2, adjust=False).mean()
            d = k.ewm(com=2, adjust=False).mean()
            if pd.notna(k.iloc[-1]):
                result["kdj_k"] = float(k.iloc[-1])
                result["kdj_d"] = float(d.iloc[-1])
                result["kdj_j"] = result["kdj_k"] * 3 - result["kdj_d"] * 2
        except Exception as e:
            logger.debug(f"KDJ计算失败: {e}")

        # 成交量比率（仅供参考与入库，不参与技术面权重）
        if "volume" in df.columns and len(df) >= 21:
            recent_vol = float(df["volume"].iloc[-1])
            avg_vol = float(df["volume"].iloc[-21:-1].mean())
            result["volume_ratio"] = recent_vol / avg_vol if avg_vol > 0 else 1.0

        return result

    # ── 市场状态判断 ─────────────────────────────────────────────
    @staticmethod
    def _detect_regime(df: pd.DataFrame, indicators: dict, cfg) -> dict:
        """
        用 ADX(14) + MA20 斜率判断趋势/震荡。
        ADX >= adx_trend_threshold 且 MA20 斜率显著 → 趋势市；否则震荡市。
        """
        out = {"regime": "unknown", "adx": None, "ma20_slope_pct": None}
        try:
            if len(df) < 30:
                return out
            high = df["high"].astype(float)
            low = df["low"].astype(float)
            close = df["close"].astype(float)
            n = 14

            up_move = high.diff()
            down_move = -low.diff()
            plus_dm = pd.Series(np.where((up_move > down_move) & (up_move > 0), up_move, 0.0), index=df.index)
            minus_dm = pd.Series(np.where((down_move > up_move) & (down_move > 0), down_move, 0.0), index=df.index)

            tr = pd.concat([
                high - low,
                (high - close.shift()).abs(),
                (low - close.shift()).abs(),
            ], axis=1).max(axis=1)

            atr = tr.ewm(alpha=1 / n, adjust=False).mean()
            plus_di = 100 * plus_dm.ewm(alpha=1 / n, adjust=False).mean() / atr.replace(0, np.nan)
            minus_di = 100 * minus_dm.ewm(alpha=1 / n, adjust=False).mean() / atr.replace(0, np.nan)
            dx = 100 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0, np.nan)
            adx = dx.ewm(alpha=1 / n, adjust=False).mean()

            adx_v = float(adx.iloc[-1]) if pd.notna(adx.iloc[-1]) else None
            out["adx"] = adx_v

            # MA20 斜率（近5根K线的百分比变化）
            ma20 = close.rolling(20).mean()
            slope_pct = None
            if len(ma20.dropna()) >= 6:
                a, b = float(ma20.iloc[-6]), float(ma20.iloc[-1])
                if a > 0:
                    slope_pct = (b - a) / a * 100
            out["ma20_slope_pct"] = slope_pct

            threshold = getattr(cfg, "adx_trend_threshold", 25.0)
            slope_min = getattr(cfg, "trend_slope_min_pct", 0.3)
            if adx_v is not None and adx_v >= threshold and slope_pct is not None and abs(slope_pct) >= slope_min:
                out["regime"] = "trend_up" if slope_pct > 0 else "trend_down"
            elif adx_v is not None:
                out["regime"] = "range"
        except Exception as e:
            logger.debug(f"regime判断失败: {e}")
        return out

    # ── 技术面评分 ───────────────────────────────────────────────
    @staticmethod
    def score(indicators: dict, cfg=None) -> tuple[float, bool]:
        """
        将技术指标转换为0~100的技术面评分。
        低分=超卖（潜在买点），高分=超买（潜在卖点）。
        返回 (score, has_data)。

        V3.1: regime 感知——
        - 震荡市(range)：均值回归子项（RSI/BB/KDJ）全权重生效
        - 趋势市(trend)：均值回归子项权重减半，且向趋势方向偏置
          （上升趋势中"超卖"不再产生同等强度的买入分）
        """
        cfg = cfg or settings
        regime = indicators.get("regime", "unknown")
        in_trend = regime in ("trend_up", "trend_down")
        trend_dir = 1 if regime == "trend_up" else (-1 if regime == "trend_down" else 0)

        # 均值回归子项在趋势市的权重折减系数
        mr_damp = getattr(cfg, "trend_mr_dampening", 0.5) if in_trend else 1.0

        items: list[tuple[float, float]] = []

        rsi = indicators.get("rsi_14")
        if rsi is not None:
            items.append((float(rsi), 0.30 * mr_damp))

        bb_pos = indicators.get("bb_position")
        if bb_pos is not None:
            items.append((_clip(float(bb_pos) * 100), 0.25 * mr_damp))

        kdj_k = indicators.get("kdj_k")
        if kdj_k is not None:
            items.append((_clip(float(kdj_k)), 0.10 * mr_damp))

        # MACD 动能（尺度不变：柱值/价格）。动量方向本身是趋势跟随信号，不折减。
        macd_pct = indicators.get("macd_hist_pct")
        if macd_pct is None and indicators.get("macd_histogram") is not None:
            price = indicators.get("current_price", 0)
            macd_pct = indicators["macd_histogram"] / price if price else None
        if macd_pct is not None:
            # ±0.5% 的柱值幅度映射满 ±50 分
            macd_norm = 50 + _clip(macd_pct / 0.005 * 50, -50, 50)
            items.append((macd_norm, 0.20))

        # 价格相对 MA20 的位置
        ma20 = indicators.get("ma_20")
        close = indicators.get("current_price")
        if ma20 and ma20 > 0 and close:
            ma_pct = (close - ma20) / ma20 * 100
            items.append((50 + _clip(ma_pct * 2, -50, 50), 0.15))

        if not items:
            return 50.0, False

        score = _weighted_average(items)

        # 趋势市偏置：向趋势方向拉 trend_bias 分，抑制逆势信号
        if in_trend and trend_dir != 0:
            bias = getattr(cfg, "trend_bias_points", 10.0)
            score = _clip(score + trend_dir * bias)

        return _clip(score), True


# ═══════════════════════════════════════════════════════════════
# 综合计算器
# ═══════════════════════════════════════════════════════════════

class IndicatorCalculator:
    """
    综合指标计算器：汇总四个维度 → 输出 ScoreBundle。
    回测与实盘共用此入口，保证行为一致。
    """

    def __init__(self, strategy_cfg=None):
        self.cfg = strategy_cfg or settings

    def calculate_composite_score(
        self,
        technical_indicators: dict,
        funding_data: dict,
        sentiment_data: dict,
        fundamental_data: dict,
        current_price: Optional[float] = None,
    ) -> ScoreBundle:
        bundle = ScoreBundle()

        if current_price and "current_price" not in technical_indicators:
            technical_indicators["current_price"] = current_price

        # ── 各维度评分（返回 (score, has_data)）──────────────────
        bundle.technical, bundle.technical_available = TechnicalIndicators.score(
            technical_indicators, self.cfg
        )
        bundle.regime = technical_indicators.get("regime", "unknown")
        bundle.adx = technical_indicators.get("adx")

        bundle.funding, bundle.funding_available = self._score_funding(funding_data)
        bundle.sentiment, bundle.sentiment_available = self._score_sentiment(sentiment_data)
        bundle.llm_confidence = sentiment_data.get("llm_confidence", 1.0)
        bundle.fundamental, bundle.fundamental_available = self._score_fundamental(fundamental_data)

        # ── 综合评分：仅对「有真实数据」的维度加权并归一化 ─────────
        dims = [
            (bundle.technical, self.cfg.weight_technical, bundle.technical_available),
            (bundle.funding, self.cfg.weight_funding, bundle.funding_available),
            (bundle.sentiment, self.cfg.weight_sentiment, bundle.sentiment_available),
            (bundle.fundamental, self.cfg.weight_fundamental, bundle.fundamental_available),
        ]
        available = [(s, w) for s, w, ok in dims if ok]
        bundle.composite = _weighted_average(available, default=50.0)

        # ── 矛盾检测（技术 vs 情绪，且两者都要有真实数据）──────────
        if bundle.technical_available and bundle.sentiment_available:
            diff = abs(bundle.technical - bundle.sentiment)
            if diff >= self.cfg.contradiction_threshold:
                bundle.contradiction_detected = True
                if diff >= 50:
                    bundle.contradiction_severity = "高"
                elif diff >= 40:
                    bundle.contradiction_severity = "中"
                else:
                    bundle.contradiction_severity = "低"
                # V3.1 修复：折扣=向中性50收缩（原实现 composite*=0.7 会让
                # 低分BUY信号变得更极端，方向性错误）
                bundle.composite = 50 + (bundle.composite - 50) * (1 - self.cfg.contradiction_discount)
                logger.info(
                    f"矛盾检测触发: 技术面={bundle.technical:.1f} vs 情绪面={bundle.sentiment:.1f}, "
                    f"差值={diff:.1f}, 严重程度={bundle.contradiction_severity}"
                )

        bundle.composite = _clip(bundle.composite)

        bundle.raw = {
            **technical_indicators,
            **funding_data,
            **sentiment_data,
            **fundamental_data,
        }
        return bundle

    # ── 资金面 ──────────────────────────────────────────────────
    def _score_funding(self, data: dict) -> tuple[float, bool]:
        """
        低分=资金面利多（费率极负/爆仓充分释放），高分=资金面利空。
        V3.1: 权重归一化；'estimated' 来源的占位费率不计入。
        """
        items: list[tuple[float, float]] = []

        rate = data.get("funding_rate")
        rate_is_real = data.get("funding_rate_source", "real") != "estimated"
        if rate is not None and rate_is_real:
            # -0.003 → 0分（极度利多），0 → 50，+0.003 → 100
            items.append((_clip(50 + (rate / 0.003) * 50), 0.40))

        oi_change = data.get("oi_change_pct")
        if oi_change is not None:
            items.append((_clip(50 + float(oi_change)), 0.25))

        liq = data.get("liquidation_1h_usd")
        if liq is not None and data.get("liquidation_source", "real") != "placeholder":
            if liq > 5e8:
                liq_score = 20
            elif liq > 1e8:
                liq_score = 35
            elif liq < 1e7:
                liq_score = 55
            else:
                liq_score = 50
            items.append((liq_score, 0.20))

        etf_flow = data.get("etf_flow_usd")
        if etf_flow is not None:
            items.append((_clip(50 - (etf_flow / 3e8) * 20, 20, 80), 0.15))

        if not items:
            return 50.0, False
        return _clip(_weighted_average(items)), True

    # ── 情绪面 ──────────────────────────────────────────────────
    def _score_sentiment(self, data: dict) -> tuple[float, bool]:
        items: list[tuple[float, float]] = []

        fg = data.get("fear_greed_index")
        # V3.1: 移除"用RSI反填FGI"的循环论证；只接受真实FGI
        if fg is not None and data.get("fear_greed_source", "real") != "derived":
            items.append((_clip(float(fg)), 0.40))

        llm_avg = data.get("llm_sentiment_avg")
        llm_has_news = data.get("llm_news_count", 0) > 0
        if llm_avg is not None and llm_has_news:
            items.append((_clip(50 + float(llm_avg) * 5), 0.35))

        narrative = data.get("narrative_heat")
        if narrative is not None and data.get("narrative_source", "real") != "default":
            items.append((_clip(float(narrative) * 10), 0.25))

        if not items:
            return 50.0, False
        return _clip(_weighted_average(items)), True

    # ── 基本面 ──────────────────────────────────────────────────
    def _score_fundamental(self, data: dict) -> tuple[float, bool]:
        items: list[tuple[float, float]] = []

        nvt = data.get("nvt_ratio")
        if nvt is not None:
            nvt_score = 20 if nvt < 50 else 45 if nvt < 100 else 65 if nvt < 150 else 85
            items.append((nvt_score, 0.30))

        mvrv = data.get("mvrv_ratio")
        if mvrv is not None:
            mvrv_score = 15 if mvrv < 1.0 else 40 if mvrv < 2.0 else 65 if mvrv < 3.5 else 90
            items.append((mvrv_score, 0.30))

        btc_dom_change = data.get("btc_dominance_change_7d")
        if btc_dom_change is not None:
            items.append((_clip(50 - float(btc_dom_change) * 5, 20, 80), 0.20))

        whale_inflow = data.get("whale_exchange_inflow_btc")
        if whale_inflow is not None:
            if whale_inflow > 1000:
                w = 80
            elif whale_inflow > 500:
                w = 65
            elif whale_inflow < -500:
                w = 25
            else:
                w = 50
            items.append((w, 0.20))

        if not items:
            return 50.0, False
        return _clip(_weighted_average(items)), True
