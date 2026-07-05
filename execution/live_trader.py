"""
实盘执行器骨架（V3.1 新增）—— 默认禁用

⚠️ 启用前必读：
1. 顺序：修复后的回测为正 → 纸面交易跑至少4~8周仍为正 → 才考虑极小资金实盘。
2. 合规：请只通过你所在司法辖区持牌/注册的交易所进行，并自行确认当地法规
   （例如在日本，应使用金融厅注册的交易所进行现货交易；杠杆和海外无牌平台
   有额外限制）。本模块只做现货市价单。
3. 双重开关：必须同时满足以下两个条件才会真正下单——
   EXECUTION_MODE=live
   LIVE_TRADING_CONFIRM=I_UNDERSTAND_THE_RISKS
   缺一即静默降级为纸面模式。
4. 所有单都经过 RiskManager；单笔美元上限默认 $100，请从更小开始。

依赖：pip install ccxt
"""
from typing import Optional
from loguru import logger

from config.settings import settings
from execution.risk import RiskManager, RiskConfig

CONFIRM_TOKEN = "I_UNDERSTAND_THE_RISKS"

# ccxt 现货交易对映射
CCXT_SYMBOL = {
    "BTC": "BTC/USDT", "ETH": "ETH/USDT", "BNB": "BNB/USDT",
    "SOL": "SOL/USDT", "XRP": "XRP/USDT", "ADA": "ADA/USDT",
    "AVAX": "AVAX/USDT", "DOT": "DOT/USDT", "LINK": "LINK/USDT",
}


class LiveTrader:
    """现货实盘执行器。接口与 PaperTrader 对齐：on_signal / on_price_tick / summary"""

    def __init__(self):
        # 是否真的处于 live 模式由调用方(build_trader)决定,这里只做真正的安全闸：
        # 双重确认 token + 交易所API凭证，缺一即拒绝实例化。
        if getattr(settings, "live_trading_confirm", "") != CONFIRM_TOKEN:
            raise RuntimeError(
                f"实盘未确认：请在 .env 设置 LIVE_TRADING_CONFIRM={CONFIRM_TOKEN}"
            )
        exchange_id = getattr(settings, "exec_exchange", "binance")
        api_key = getattr(settings, "exec_exchange_api_key", None)
        api_secret = getattr(settings, "exec_exchange_api_secret", None)
        if not api_key or not api_secret:
            raise RuntimeError("缺少交易所 API Key/Secret（EXEC_EXCHANGE_API_KEY/SECRET）")

        import ccxt  # 延迟导入，未启用实盘时不需要安装
        klass = getattr(ccxt, exchange_id)
        self.exchange = klass({
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
            "options": {"defaultType": "spot"},
        })
        balance = self._fetch_usdt_balance()
        self.risk = RiskManager(
            RiskConfig(
                max_position_pct=getattr(settings, "exec_max_position_pct", 0.05),
                max_open_positions=getattr(settings, "exec_max_open_positions", 3),
                max_daily_loss_pct=getattr(settings, "exec_max_daily_loss_pct", 0.03),
                max_total_drawdown_pct=getattr(settings, "exec_max_total_drawdown_pct", 0.15),
                max_order_usd=getattr(settings, "exec_max_order_usd", 100.0),
                allow_short=False,  # 现货硬性禁止做空
            ),
            initial_capital=balance,
        )
        self._open_orders: dict[str, dict] = {}
        logger.warning(
            f"⚠️ 实盘执行器已启用 | 交易所={exchange_id} | USDT余额=${balance:.2f} | "
            f"单笔上限=${self.risk.cfg.max_order_usd}"
        )

    def _fetch_usdt_balance(self) -> float:
        bal = self.exchange.fetch_balance()
        return float(bal.get("USDT", {}).get("free", 0) or 0)

    def on_signal(self, signal) -> Optional[dict]:
        coin = signal.coin_id
        symbol = CCXT_SYMBOL.get(coin)
        price = float(signal.price_at_signal or 0)
        if not symbol or price <= 0:
            return None

        is_buy = "BUY" in signal.signal_type
        held = self._held_amount(coin)

        # SELL 信号：只平已有多头（现货语义），绝不开空
        if not is_buy:
            if held > 0:
                return self._market_sell(coin, symbol, held, reason=signal.signal_type)
            return None

        if held > 0:
            return None  # 已持有，不加仓

        equity = self._fetch_usdt_balance()
        suggest_pct = (signal.position_suggestion_pct or 5.0) / 100.0
        order_usd = min(equity * min(suggest_pct, self.risk.cfg.max_position_pct),
                        self.risk.cfg.max_order_usd)

        allowed, reason = self.risk.check_order("long", order_usd, equity, len(self._open_orders))
        if not allowed:
            logger.info(f"[实盘] {coin} {signal.signal_type} 被风控拦截: {reason}")
            return None

        try:
            order = self.exchange.create_market_buy_order(
                symbol, None, params={"quoteOrderQty": round(order_usd, 2)}
            )
            self._open_orders[coin] = {
                "entry_usd": order_usd,
                "stop_loss": float(signal.stop_loss_suggestion) if signal.stop_loss_suggestion else None,
                "take_profit": float(signal.take_profit_suggestion) if signal.take_profit_suggestion else None,
                "order_id": order.get("id"),
            }
            logger.warning(f"[实盘] ✅ 市价买入 {symbol} ${order_usd:.2f} | 订单={order.get('id')}")
            return {"action": "open", "coin": coin, "order": order.get("id")}
        except Exception as e:
            logger.error(f"[实盘] 下单失败 {symbol}: {e}")
            return None

    def on_price_tick(self, prices: dict[str, float]):
        """止损止盈检查（简化：软止损，由本进程监控。生产建议改用交易所OCO单）"""
        for coin, meta in list(self._open_orders.items()):
            price = prices.get(coin)
            if price is None:
                continue
            sl, tp = meta.get("stop_loss"), meta.get("take_profit")
            if (sl and price <= sl) or (tp and price >= tp):
                symbol = CCXT_SYMBOL[coin]
                held = self._held_amount(coin)
                if held > 0:
                    reason = "stop_loss" if (sl and price <= sl) else "take_profit"
                    self._market_sell(coin, symbol, held, reason=reason)

    def _held_amount(self, coin: str) -> float:
        try:
            bal = self.exchange.fetch_balance()
            return float(bal.get(coin, {}).get("free", 0) or 0)
        except Exception:
            return 0.0

    def _market_sell(self, coin: str, symbol: str, amount: float, reason: str) -> Optional[dict]:
        try:
            order = self.exchange.create_market_sell_order(symbol, amount)
            meta = self._open_orders.pop(coin, {})
            equity = self._fetch_usdt_balance()
            # 粗略回报风控（精确盈亏可从交易所成交记录对账）
            self.risk.on_trade_closed(0.0, equity)
            logger.warning(f"[实盘] ✅ 市价卖出 {symbol} x{amount} ({reason})")
            return {"action": "close", "coin": coin, "order": order.get("id"), "reason": reason}
        except Exception as e:
            logger.error(f"[实盘] 平仓失败 {symbol}: {e}")
            return None

    def summary(self, prices=None) -> dict:
        return {
            "mode": "live",
            "usdt_balance": round(self._fetch_usdt_balance(), 2),
            "tracked_positions": self._open_orders,
            "risk": self.risk.snapshot(),
        }


def build_trader(mode: Optional[str] = None):
    """
    工厂：按执行模式返回执行器。
    mode=None → 兼容旧行为，读取静态 settings.execution_mode（进程启动时的首次调用）。
    mode=<str> → 调用方已从数据库解析出生效模式（界面可实时切换，无需重启）。
    off   → None（只推送，不执行，旧行为）
    paper → PaperTrader（默认推荐）
    live  → LiveTrader（需双重确认，否则降级 paper）
    """
    mode = mode if mode is not None else getattr(settings, "execution_mode", "off")
    if mode == "off":
        return None
    if mode == "live":
        try:
            return LiveTrader()
        except Exception as e:
            logger.error(f"实盘执行器初始化失败，降级为纸面模式: {e}")
    from execution.paper_trader import PaperTrader
    return PaperTrader()
