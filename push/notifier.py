"""
推送通知服务
PRD V3.0 第8章「推送通知系统」
支持：钉钉Webhook + 企业微信Webhook
包含：频率控制、推送模板、静默时段检查
"""
import hashlib
import hmac
import base64
import time
from datetime import datetime, timezone
from typing import Optional
import httpx
from loguru import logger

from config.settings import settings
from signal_engine.synthesizer import TradeSignal
from storage.redis_client import redis_client


# ─── 推送消息模板 ──────────────────────────────────────────
def format_signal_message(signal: TradeSignal) -> str:
    """格式化信号推送 - 手机端每行独立，清晰直观"""
    is_buy = "BUY" in signal.signal_type

    emoji_map = {
        "STRONG_BUY": "🟢🟢", "BUY": "🟢",
        "STRONG_SELL": "🔴🔴", "SELL": "🔴", "EMERGENCY": "🚨",
    }
    name_map = {
        "STRONG_BUY": "强烈买入", "BUY": "建议买入",
        "STRONG_SELL": "强烈卖出", "SELL": "建议卖出", "EMERGENCY": "紧急预警",
    }
    sig_emoji = emoji_map.get(signal.signal_type, "⚪")
    sig_name  = name_map.get(signal.signal_type, signal.signal_type)

    if signal.level == "L0":
        ts_str = signal.created_at.strftime("%H:%M") if signal.created_at else ""
        lines = [
            "🚨 **【L0·红色警报】" + signal.coin_id + "**",
            "",
            signal.llm_reason or "",
            "",
            "**⚡ 立即检查仓位，优先止损！**",
            "",
            "🕐 " + ts_str + " · 仅供参考，非投资建议",
        ]
        return "\n".join(lines)

    raw = signal.trigger_indicators or {}
    rsi     = raw.get("rsi_14")
    funding = raw.get("funding_rate")
    fg      = raw.get("fear_greed_index")

    def fmt_price(v):
        """自适应精度：68001→$68,001；1.234→$1.234；0.00012345→$0.00012345"""
        if v is None:
            return "N/A"
        v = float(v)
        if v >= 1000:
            return "${:,.2f}".format(v).rstrip("0").rstrip(".")
        if v >= 1:
            return "${:,.3f}".format(v).rstrip("0").rstrip(".")
        return "${:.8f}".format(v).rstrip("0").rstrip(".")

    rsi_str     = "{:.1f}".format(rsi) if rsi is not None else "N/A"
    funding_str = "{:.4f}%".format(funding * 100) if funding is not None else "N/A"
    fg_str      = str(int(fg)) if fg is not None else "N/A"
    price_str   = fmt_price(signal.price_at_signal)
    sl_str      = fmt_price(signal.stop_loss_suggestion)
    tp_str      = fmt_price(signal.take_profit_suggestion)
    pos_str     = "{:.0f}%".format(signal.position_suggestion_pct) if signal.position_suggestion_pct else "N/A"
    conf_str    = "{:.0%}".format(signal.llm_confidence) if signal.llm_confidence else "N/A"
    ts_str      = signal.created_at.strftime("%m-%d %H:%M") if signal.created_at else ""

    def score_icon(s, buy):
        if s is None:
            return "▪️"
        if buy:
            if s <= 30: return "🔵🔵🔵"
            if s <= 40: return "🔵🔵▫️"
            if s <= 50: return "🔵▫️▫️"
            return "▫️▫️▫️"
        else:
            if s >= 70: return "🔴🔴🔴"
            if s >= 60: return "🔴🔴▫️"
            if s >= 50: return "🔴▫️▫️"
            return "▫️▫️▫️"

    def score_line(label, score, buy):
        if score is None:
            return label + "　N/A"
        return label + "　" + score_icon(score, buy) + " {:.0f}分".format(score)

    contra = "⚠️ 多维背离·已折扣" if signal.contradiction_detected else "✅ 多维同向"
    direction = "📈 做多" if is_buy else "📉 做空"
    sep = "━━━━━━━━━━━━━━━━"
    title = sig_emoji + " **【" + sig_name + "·" + signal.level + "】" + signal.coin_id + "/USDT**"
    composite_str = "{:.1f}".format(signal.composite_score)

    lines = [
        title,
        sep,
        "📍 价格　　" + price_str,
        "📊 综合评分　**" + composite_str + "** / 100",
        sep,
        score_line("📐 技术面", signal.score_technical, is_buy),
        score_line("💰 资金面", signal.score_funding, is_buy),
        score_line("😱 情绪面", signal.score_sentiment, is_buy),
        score_line("🔗 基本面", signal.score_fundamental, is_buy),
        sep,
        "📈 RSI　　" + rsi_str,
        "💹 资金费率　" + funding_str,
        "😨 恐惧指数　" + fg_str,
        sep,
        "🤖 AI研判：" + (signal.llm_reason or "多维指标共振"),
        "🎯 置信度　" + conf_str + "　" + contra,
        sep,
        "💡 建议方向　" + direction,
        "📦 建议仓位　" + pos_str,
        "🛑 参考止损　" + sl_str,
        "🎯 参考目标　" + tp_str,
        sep,
        "[✅ 已执行多] [🔻 已执行空] [⏭ 忽略]",
        "⚠️ 仅供参考，非投资建议　🕐 " + ts_str,
    ]

    return "\n".join(lines)



def format_contradiction_alert(coin_id: str, tech_score: float, sentiment_score: float, detail: dict) -> str:
    """矛盾检测预警消息模板"""
    diff = abs(tech_score - sentiment_score)
    severity = detail.get("severity", "中")
    suggestion = detail.get("suggestion", "降低仓位，等待方向明朗")

    return f"""⚠️ **【矛盾检测 · L2】背离预警**
━━━━━━━━━━━━━━━━━━━━━━
标的：{coin_id}/USDT
技术面评分：{tech_score:.1f}/100（{"超买区" if tech_score > 65 else "超卖区" if tech_score < 35 else "中性区"}）
情绪面评分：{sentiment_score:.1f}/100（{"贪婪区" if sentiment_score > 65 else "恐惧区" if sentiment_score < 35 else "中性区"}）
背离幅度：{diff:.1f}分（{severity}级背离）
━━━━━━━━━━━━━━━━━━━━━━
🤖 AI判断：{detail.get('type', '未知背离')} | 主导因素：{detail.get('dominant_factor', '未知')}
💡 建议：{suggestion}
风险等级：{detail.get('risk_level', '中')}
⚠️ 仅供参考，非投资建议"""


class DingTalkPusher:
    """
    钉钉自定义机器人推送
    文档: https://open.dingtalk.com/document/robots/custom-robot-access
    """

    def __init__(self):
        self.webhook = settings.dingtalk_webhook
        self.secret = settings.dingtalk_secret

    def _sign(self) -> tuple[str, str]:
        """生成钉钉签名（如果启用了加签验证）"""
        timestamp = str(round(time.time() * 1000))
        secret_enc = self.secret.encode("utf-8")
        string_to_sign = f"{timestamp}\n{self.secret}"
        string_to_sign_enc = string_to_sign.encode("utf-8")
        hmac_code = hmac.new(secret_enc, string_to_sign_enc, digestmod=hashlib.sha256).digest()
        sign = base64.b64encode(hmac_code).decode("utf-8")
        return timestamp, sign

    async def send_markdown(self, title: str, content: str) -> bool:
        """发送Markdown格式消息"""
        if not self.webhook:
            logger.warning("钉钉Webhook未配置，跳过推送")
            return False

        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": content,
            },
            "at": {"isAtAll": False},
        }

        url = self.webhook
        params = {}
        if self.secret:
            timestamp, sign = self._sign()
            params = {"timestamp": timestamp, "sign": sign}

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(url, json=payload, params=params)
                result = resp.json()
                if result.get("errcode") == 0:
                    logger.info("✅ 钉钉推送成功")
                    return True
                else:
                    logger.error(f"❌ 钉钉推送失败: {result}")
                    return False
        except Exception as e:
            logger.error(f"❌ 钉钉推送异常: {e}")
            return False

    async def send_text(self, content: str, at_all: bool = False) -> bool:
        """发送纯文本消息（L0警报使用）"""
        if not self.webhook:
            return False

        payload = {
            "msgtype": "text",
            "text": {"content": content},
            "at": {"isAtAll": at_all},
        }

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(self.webhook, json=payload)
                return resp.json().get("errcode") == 0
        except Exception as e:
            logger.error(f"❌ 钉钉文本推送异常: {e}")
            return False


class WeChatPusher:
    """
    企业微信机器人推送
    文档: https://developer.work.weixin.qq.com/document/path/91770
    """

    def __init__(self):
        self.webhook = settings.wechat_webhook

    async def send_markdown(self, content: str) -> bool:
        """发送Markdown消息"""
        if not self.webhook:
            logger.warning("企业微信Webhook未配置，跳过推送")
            return False

        payload = {
            "msgtype": "markdown",
            "markdown": {"content": content},
        }

        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.post(self.webhook, json=payload)
                result = resp.json()
                if result.get("errcode") == 0:
                    logger.info("✅ 企业微信推送成功")
                    return True
                else:
                    logger.error(f"❌ 企业微信推送失败: {result}")
                    return False
        except Exception as e:
            logger.error(f"❌ 企业微信推送异常: {e}")
            return False


class PushManager:
    """
    推送管理器
    统一管理推送频率控制、静默时段、双通道发送
    """

    def __init__(self):
        self.dingtalk = DingTalkPusher()
        self.wechat = WeChatPusher()

    def _is_quiet_time(self, start: int, end: int) -> bool:
        """判断当前是否在静默时段"""
        now_hour = datetime.now().hour

        if start > end:  # 跨日：如 23:00 ~ 07:00
            return now_hour >= start or now_hour < end
        else:            # 同日：如 02:00 ~ 06:00
            return start <= now_hour < end

    async def _check_daily_limit(self, limit: int) -> bool:
        """检查今日推送是否超出上限"""
        try:
            count = await redis_client.get_daily_push_count()
            return count >= limit
        except Exception:
            return False

    async def push_signal(
        self,
        signal: TradeSignal,
        channels: list[str] = None,
    ) -> dict[str, bool]:
        """
        推送交易信号
        channels: ["dingtalk", "wechat"] 默认双通道
        """
        if not settings.push_enabled:
            logger.info("推送已全局禁用")
            return {}

        # L0 穿透所有限制
        if signal.level != "L0":
            from config.live_config import get_effective_config
            cfg = await get_effective_config()

            # 静默时段检查
            if self._is_quiet_time(cfg["quiet_start_hour"], cfg["quiet_end_hour"]):
                logger.info(f"静默时段，跳过推送: {signal.coin_id} {signal.signal_type}")
                return {}

            # 每日上限检查
            if await self._check_daily_limit(cfg["daily_push_limit"]):
                logger.warning(f"今日推送已达上限({cfg['daily_push_limit']}条)，跳过推送")
                return {}

            # 最低推送级别检查
            level_priority = {"L0": 0, "L1": 1, "L2": 2, "L3": 3, "L4": 4}
            min_level_priority = level_priority.get(cfg["push_min_level"], 1)
            signal_priority = level_priority.get(signal.level, 4)
            if signal_priority > min_level_priority:
                logger.debug(f"信号级别 {signal.level} 低于最低推送级别 {cfg['push_min_level']}，跳过")
                return {}

        channels = channels or ["dingtalk", "wechat"]
        message = format_signal_message(signal)
        title = f"AlphaSentinel | {signal.coin_id} {signal.signal_type}"

        results = {}
        for channel in channels:
            try:
                if channel == "dingtalk":
                    if signal.level == "L0":
                        # L0 使用文本消息 + @all
                        success = await self.dingtalk.send_text(message, at_all=True)
                    else:
                        success = await self.dingtalk.send_markdown(title, message)
                    results["dingtalk"] = success

                elif channel == "wechat":
                    success = await self.wechat.send_markdown(message)
                    results["wechat"] = success

            except Exception as e:
                logger.error(f"推送通道 {channel} 异常: {e}")
                results[channel] = False

        # 记录推送计数
        if any(results.values()):
            try:
                await redis_client.increment_daily_push_count()
            except Exception:
                pass

        return results

    async def push_daily_report(self, report_content: str) -> dict[str, bool]:
        """推送每日研判报告（L4）"""
        from config.live_config import get_effective_config
        cfg = await get_effective_config()
        if self._is_quiet_time(cfg["quiet_start_hour"], cfg["quiet_end_hour"]) and not report_content.startswith("🔴"):
            return {}

        results = {}
        try:
            results["dingtalk"] = await self.dingtalk.send_markdown(
                "AlphaSentinel 每日研判", report_content
            )
        except Exception as e:
            logger.error(f"日报推送失败: {e}")
            results["dingtalk"] = False

        try:
            results["wechat"] = await self.wechat.send_markdown(report_content)
        except Exception:
            results["wechat"] = False

        return results

    async def push_contradiction_alert(
        self,
        coin_id: str,
        tech_score: float,
        sentiment_score: float,
        detail: dict,
    ) -> dict[str, bool]:
        """推送矛盾检测预警（L2）"""
        message = format_contradiction_alert(coin_id, tech_score, sentiment_score, detail)
        results = {}
        try:
            results["dingtalk"] = await self.dingtalk.send_markdown(
                f"矛盾检测预警 · {coin_id}", message
            )
        except Exception as e:
            logger.error(f"矛盾预警推送失败: {e}")
        return results


# 全局推送管理器
push_manager = PushManager()

def format_scan_alert_message(alert) -> str:
    """市场扫描警报消息(V3.2)——观察提示,非交易信号"""
    detector_label = {
        "breakout": "🚀 横盘突破", "spike_up": "📈 急速上涨",
        "spike_down": "📉 急速下跌", "listing_recovery": "🆕 新币洗盘回升",
    }.get(alert.detector, alert.detector)

    def fp(v):
        if v is None:
            return "N/A"
        v = float(v)
        if v >= 1000:
            return "${:,.2f}".format(v).rstrip("0").rstrip(".")
        if v >= 1:
            return "${:,.4f}".format(v).rstrip("0").rstrip(".")
        return "${:.8f}".format(v).rstrip("0").rstrip(".")

    lines = [
        f"📡 **【市场扫描】{alert.coin_id}** · {detector_label}",
        "━━━━━━━━━━━━━━━━",
        f"💰 现价\u3000{fp(alert.price_at_alert)}",
    ]
    if alert.change_24h_pct is not None:
        sign = "+" if alert.change_24h_pct >= 0 else ""
        lines.append(f"📊 24h\u3000{sign}{alert.change_24h_pct:.1f}%")
    if alert.volume_multiple:
        lines.append(f"🔊 量能\u3000{alert.volume_multiple}× 基线")
    lines.append(f"⚡ 强度\u3000{alert.score} / 100")
    summary = (alert.details or {}).get("summary")
    if summary:
        lines += ["━━━━━━━━━━━━━━━━", f"🔍 {summary}"]
    if alert.attribution:
        icon = "📰" if alert.attribution_type == "news_driven" else "🌊"
        lines += [f"{icon} {alert.attribution}"]
    lines += [
        "━━━━━━━━━━━━━━━━",
        "⚠️ 异动观察提示,非买卖信号。小市值急涨常伴随拉高出货,追高风险极大。",
        f"🕐 {datetime.now().strftime('%m-%d %H:%M')}",
    ]
    return chr(10).join(lines)
