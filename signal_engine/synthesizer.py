"""
信号合成引擎
PRD V3.0 第7章「信号合成与策略引擎」
输入：四维评分包 → 输出：交易信号
"""
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional
from loguru import logger

from config.settings import settings
from indicators.calculator import ScoreBundle
from storage.redis_client import redis_client


@dataclass
class TradeSignal:
    """交易信号数据结构"""
    coin_id: str
    signal_type: str          # STRONG_BUY|BUY|HOLD|SELL|STRONG_SELL
    level: str                # L0|L1|L2|L3
    composite_score: float
    score_technical: float
    score_funding: float
    score_sentiment: float
    score_fundamental: float
    trigger_indicators: dict
    llm_reason: str
    llm_confidence: float
    contradiction_detected: bool
    price_at_signal: Optional[float] = None
    stop_loss_suggestion: Optional[float] = None
    take_profit_suggestion: Optional[float] = None
    position_suggestion_pct: Optional[float] = None
    created_at: datetime = None

    def __post_init__(self):
        if self.created_at is None:
            self.created_at = datetime.now(timezone.utc)


class SignalSynthesizer:
    """
    信号合成器
    读取评分包 → 判断信号类型 → 冷却期检查 → 输出信号
    """

    def __init__(self, strategy_cfg=None):
        self.cfg = strategy_cfg or settings

    async def synthesize(
        self,
        coin_id: str,
        score_bundle: ScoreBundle,
        current_price: Optional[float] = None,
        llm_reason: str = "",
    ) -> Optional[TradeSignal]:
        """
        核心信号合成逻辑
        PRD 7.2 信号合成代码
        """
        composite = score_bundle.composite

        # 1. 矛盾折扣已在 calculator 中处理
        # 2. 确定信号类型
        signal_type = self._classify_signal(composite)

        # HOLD信号不推送
        if signal_type == "HOLD":
            return None

        # 3. 置信度门控（PRD 6.4: confidence < 0.7 不推送）
        if score_bundle.llm_confidence < self.cfg.llm_confidence_threshold:
            logger.info(
                f"[{coin_id}] 信号被门控：置信度 {score_bundle.llm_confidence:.2f} "
                f"< 阈值 {self.cfg.llm_confidence_threshold}"
            )
            return None

        # 4. 确定推送级别
        level = self._determine_level(composite, signal_type)

        # 5. 冷却期检查（Redis）
        if await self._is_in_cooldown(coin_id, signal_type, level):
            return None

        # 6. 计算止损止盈建议
        stop_loss, take_profit, position_pct = None, None, None
        if current_price:
            stop_loss, take_profit, position_pct = self._calculate_risk_params(
                signal_type, current_price, score_bundle
            )

        signal = TradeSignal(
            coin_id=coin_id,
            signal_type=signal_type,
            level=level,
            composite_score=composite,
            score_technical=score_bundle.technical,
            score_funding=score_bundle.funding,
            score_sentiment=score_bundle.sentiment,
            score_fundamental=score_bundle.fundamental,
            trigger_indicators=score_bundle.raw,
            llm_reason=llm_reason or "多维指标共振触发",
            llm_confidence=score_bundle.llm_confidence,
            contradiction_detected=score_bundle.contradiction_detected,
            price_at_signal=current_price,
            stop_loss_suggestion=stop_loss,
            take_profit_suggestion=take_profit,
            position_suggestion_pct=position_pct,
        )

        # 7. 设置冷却期
        await self._set_cooldown(coin_id, signal_type, level)

        logger.info(
            f"✅ 信号生成: [{coin_id}] {signal_type} | "
            f"级别={level} | 综合分={composite:.1f} | "
            f"置信度={score_bundle.llm_confidence:.2f}"
        )
        return signal

    def _classify_signal(self, composite: float) -> str:
        """根据综合评分分类信号"""
        if composite <= self.cfg.strong_buy_threshold:
            return "STRONG_BUY"
        elif composite <= self.cfg.buy_threshold:
            return "BUY"
        elif composite >= self.cfg.strong_sell_threshold:
            return "STRONG_SELL"
        elif composite >= self.cfg.sell_threshold:
            return "SELL"
        else:
            return "HOLD"

    def _determine_level(self, composite: float, signal_type: str) -> str:
        """确定信号推送级别"""
        if signal_type in ("STRONG_BUY", "STRONG_SELL"):
            return "L1"
        elif signal_type in ("BUY", "SELL"):
            return "L2"
        return "L3"

    async def _is_in_cooldown(self, coin_id: str, signal_type: str, level: str) -> bool:
        """检查冷却期"""
        try:
            in_cooldown = await redis_client.is_in_cooldown(coin_id, signal_type)
            if in_cooldown:
                logger.debug(f"[{coin_id}] {signal_type} 在冷却期中，跳过")
            return in_cooldown
        except Exception as e:
            logger.warning(f"Redis冷却期检查失败: {e}，默认不冷却")
            return False

    async def _set_cooldown(self, coin_id: str, signal_type: str, level: str):
        """设置冷却期"""
        cooldown_map = {
            "L0": 0,    # L0不设冷却
            "L1": self.cfg.cooldown_l1_seconds,
            "L2": self.cfg.cooldown_l2_seconds,
            "L3": self.cfg.cooldown_l3_seconds,
        }
        ttl = cooldown_map.get(level, self.cfg.cooldown_l1_seconds)
        if ttl > 0:
            try:
                await redis_client.set_signal_cooldown(coin_id, signal_type, ttl)
            except Exception as e:
                logger.warning(f"Redis冷却期设置失败: {e}")

    def _calculate_risk_params(
        self,
        signal_type: str,
        price: float,
        bundle: ScoreBundle,
    ) -> tuple[Optional[float], Optional[float], Optional[float]]:
        """
        计算止损止盈建议和仓位建议
        基于信号强度动态调整
        """
        is_buy = "BUY" in signal_type
        is_strong = "STRONG" in signal_type

        # 止损：买入信号=下方，卖出信号=上方
        if is_buy:
            stop_loss_pct = 0.05 if is_strong else 0.04   # 强信号5%止损，普通4%
            take_profit_pct = 0.10 if is_strong else 0.07
            stop_loss = price * (1 - stop_loss_pct)
            take_profit = price * (1 + take_profit_pct)
        else:
            stop_loss_pct = 0.04 if is_strong else 0.03
            take_profit_pct = 0.08 if is_strong else 0.05
            stop_loss = price * (1 + stop_loss_pct)
            take_profit = price * (1 - take_profit_pct)

        # 仓位建议：基于信号强度和置信度
        base_pct = 30 if is_strong else 20
        confidence_adj = bundle.llm_confidence  # 0~1
        contradiction_adj = 0.6 if bundle.contradiction_detected else 1.0
        position_pct = base_pct * confidence_adj * contradiction_adj

        return (
            round(stop_loss, 2),
            round(take_profit, 2),
            round(position_pct, 1),
        )


class ExtremeValueMonitor:
    """
    极值警报监控器
    PRD 5.7 极值警报机制
    独立于综合评分，直接触发L0/L1警报
    """

    async def check_flash_crash(
        self,
        coin_id: str,
        price_5min_change_pct: float,
        current_price: float,
    ) -> Optional[TradeSignal]:
        """检测价格闪崩（5分钟跌幅>5%触发L0）"""
        if price_5min_change_pct <= settings.flash_crash_pct_5min:
            alert_key = f"flash_crash_{coin_id}"
            if await redis_client.is_l0_alert_sent(alert_key):
                return None

            await redis_client.set_l0_alert_sent(alert_key, ttl=300)  # 5分钟内不重复

            logger.critical(f"🔴 L0警报：{coin_id} 5分钟闪崩 {price_5min_change_pct:.2f}%")
            return TradeSignal(
                coin_id=coin_id,
                signal_type="EMERGENCY",
                level="L0",
                composite_score=0.0,
                score_technical=0.0,
                score_funding=50.0,
                score_sentiment=0.0,
                score_fundamental=50.0,
                trigger_indicators={"price_5min_change_pct": price_5min_change_pct},
                llm_reason=f"价格5分钟内下跌 {abs(price_5min_change_pct):.2f}%，触发紧急预警",
                llm_confidence=1.0,
                contradiction_detected=False,
                price_at_signal=current_price,
            )
        return None

    async def check_liquidation_spike(
        self,
        liquidation_1h_usd: float,
    ) -> Optional[TradeSignal]:
        """检测爆仓异常（1小时爆仓>5亿$触发L0）"""
        if liquidation_1h_usd >= settings.liquidation_l0_threshold_usd:
            alert_key = "liq_spike"
            if await redis_client.is_l0_alert_sent(alert_key):
                return None

            await redis_client.set_l0_alert_sent(alert_key, ttl=600)

            logger.critical(f"🔴 L0警报：1小时全网爆仓 ${liquidation_1h_usd/1e8:.2f}亿")
            return TradeSignal(
                coin_id="MARKET",
                signal_type="EMERGENCY",
                level="L0",
                composite_score=5.0,
                score_technical=50.0,
                score_funding=0.0,
                score_sentiment=0.0,
                score_fundamental=50.0,
                trigger_indicators={"liquidation_1h_usd": liquidation_1h_usd},
                llm_reason=f"1小时全网爆仓额 ${liquidation_1h_usd/1e8:.2f}亿，超过警报阈值，系统性风险！",
                llm_confidence=1.0,
                contradiction_detected=False,
            )
        return None

    async def check_extreme_funding_rate(
        self,
        coin_id: str,
        funding_rate: float,
        current_price: float,
    ) -> Optional[TradeSignal]:
        """检测资金费率极端偏离（触发L1）"""
        is_extreme = (
            funding_rate <= settings.funding_rate_extreme_buy or
            funding_rate >= settings.funding_rate_extreme_sell
        )
        if not is_extreme:
            return None

        alert_key = f"extreme_funding_{coin_id}"
        if await redis_client.is_l0_alert_sent(alert_key):
            return None

        await redis_client.set_l0_alert_sent(alert_key, ttl=3600)

        is_buy_signal = funding_rate <= settings.funding_rate_extreme_buy
        signal_type = "STRONG_BUY" if is_buy_signal else "STRONG_SELL"
        reason = (
            f"资金费率极端偏负（{funding_rate*100:.4f}%），空头支付多头，反转可能性高"
            if is_buy_signal else
            f"资金费率极端偏正（{funding_rate*100:.4f}%），多头过于拥挤，注意回调"
        )

        logger.warning(f"⚠️ L1极值信号：{coin_id} 资金费率 {funding_rate*100:.4f}%")
        return TradeSignal(
            coin_id=coin_id,
            signal_type=signal_type,
            level="L1",
            composite_score=10.0 if is_buy_signal else 90.0,
            score_technical=50.0,
            score_funding=10.0 if is_buy_signal else 90.0,
            score_sentiment=50.0,
            score_fundamental=50.0,
            trigger_indicators={"funding_rate": funding_rate},
            llm_reason=reason,
            llm_confidence=0.85,
            contradiction_detected=False,
            price_at_signal=current_price,
        )
