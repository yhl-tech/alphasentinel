"""
纸面交易引擎（V3.1 新增）
接实盘之前的必经步骤：用真实信号 + 真实行情做模拟成交，
诚实计入手续费和滑点，积累「这套系统如果真在跑会怎样」的数据。

- 状态持久化到 data/paper_state.json（重启不丢仓位）
- 每笔平仓写入 data/paper_trades.jsonl（可直接用 pandas 分析）
- 与实盘执行器共用同一个 RiskManager 和同样的信号入口，
  未来切换实盘只换执行器，不改任何策略代码
"""
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from loguru import logger

from config.settings import settings
from execution.risk import RiskManager, RiskConfig

DATA_DIR = Path(os.environ.get("ALPHASENTINEL_DATA_DIR", "data"))
STATE_FILE = DATA_DIR / "paper_state.json"
TRADES_FILE = DATA_DIR / "paper_trades.jsonl"


class PaperTrader:
    def __init__(self, initial_capital: Optional[float] = None):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        cap = initial_capital or getattr(settings, "paper_initial_capital", 10000.0)
        self.fee = getattr(settings, "exec_fee_rate", 0.001)
        self.slippage = getattr(settings, "exec_slippage_rate", 0.0005)
        self.state = self._load_state(cap)
        self.risk = RiskManager(
            RiskConfig(
                max_position_pct=getattr(settings, "exec_max_position_pct", 0.05),
                max_open_positions=getattr(settings, "exec_max_open_positions", 3),
                max_daily_loss_pct=getattr(settings, "exec_max_daily_loss_pct", 0.03),
                max_total_drawdown_pct=getattr(settings, "exec_max_total_drawdown_pct", 0.15),
                max_order_usd=getattr(settings, "exec_max_order_usd", 500.0),
                allow_short=getattr(settings, "exec_allow_short", False),
            ),
            initial_capital=self.state["cash"],
        )

    # ── 状态持久化 ──────────────────────────────────────────────
    def _load_state(self, initial_capital: float) -> dict:
        if STATE_FILE.exists():
            try:
                with open(STATE_FILE, encoding="utf-8") as f:
                    state = json.load(f)
                logger.info(
                    f"[纸面交易] 恢复状态: 现金=${state['cash']:.2f}, "
                    f"持仓={len(state.get('positions', {}))}"
                )
                return state
            except Exception as e:
                logger.warning(f"[纸面交易] 状态文件损坏，重新初始化: {e}")
        return {"cash": initial_capital, "initial_capital": initial_capital, "positions": {}}

    def _save_state(self):
        tmp = STATE_FILE.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, ensure_ascii=False, indent=2)
        tmp.replace(STATE_FILE)

    def _log_trade(self, record: dict):
        with open(TRADES_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")

    # ── 信号入口 ────────────────────────────────────────────────
    def on_signal(self, signal) -> Optional[dict]:
        """
        接收 TradeSignal。BUY/STRONG_BUY 开多；SELL/STRONG_SELL：
        - 有多头持仓 → 平仓
        - 无持仓且允许做空 → 开空（默认关闭，现货语义）
        每个币种同时最多一个仓位；信号价即成交参考价（加滑点）。
        """
        coin = signal.coin_id
        price = float(signal.price_at_signal or 0)
        if price <= 0:
            return None

        is_buy = "BUY" in signal.signal_type
        pos = self.state["positions"].get(coin)

        # 反向信号先平仓
        if pos and ((is_buy and pos["direction"] == "short") or (not is_buy and pos["direction"] == "long")):
            return self.close_position(coin, price, reason="opposite_signal")

        if pos:
            return None  # 同向已有持仓，不加仓

        direction = "long" if is_buy else "short"
        equity = self.equity({coin: price})
        # 仓位：信号建议 与 风控上限 取小
        suggest_pct = (signal.position_suggestion_pct or 5.0) / 100.0
        pos_pct = min(suggest_pct, self.risk.cfg.max_position_pct)
        order_usd = equity * pos_pct

        allowed, reason = self.risk.check_order(
            direction, order_usd, equity, len(self.state["positions"])
        )
        if not allowed:
            logger.info(f"[纸面交易] {coin} {signal.signal_type} 被风控拦截: {reason}")
            return None

        fill = price * (1 + self.slippage) if direction == "long" else price * (1 - self.slippage)
        fee = order_usd * self.fee
        self.state["cash"] -= fee
        self.state["positions"][coin] = {
            "direction": direction,
            "entry_price": fill,
            "notional": order_usd,
            "stop_loss": float(signal.stop_loss_suggestion) if signal.stop_loss_suggestion else None,
            "take_profit": float(signal.take_profit_suggestion) if signal.take_profit_suggestion else None,
            "opened_at": datetime.now(timezone.utc).isoformat(),
            "signal_type": signal.signal_type,
            "signal_score": signal.composite_score,
            "regime": getattr(signal, "regime", None) or (signal.trigger_indicators or {}).get("regime"),
            "entry_fee": fee,
        }
        self._save_state()
        logger.info(
            f"[纸面交易] 开仓 {coin} {direction} @ {fill:.4f} | "
            f"名义=${order_usd:.2f} | SL={self.state['positions'][coin]['stop_loss']} "
            f"TP={self.state['positions'][coin]['take_profit']}"
        )
        return {"action": "open", "coin": coin, "direction": direction, "fill": fill}

    # ── 行情驱动：检查止损止盈 ───────────────────────────────────
    def on_price_tick(self, prices: dict[str, float]):
        """prices: {coin_id: latest_price}，由调度器定时喂入"""
        for coin in list(self.state["positions"].keys()):
            price = prices.get(coin)
            if price is None:
                continue
            pos = self.state["positions"][coin]
            direction = pos["direction"]
            sl, tp = pos.get("stop_loss"), pos.get("take_profit")

            hit = None
            if direction == "long":
                if sl and price <= sl:
                    hit = ("stop_loss", sl)
                elif tp and price >= tp:
                    hit = ("take_profit", tp)
            else:
                if sl and price >= sl:
                    hit = ("stop_loss", sl)
                elif tp and price <= tp:
                    hit = ("take_profit", tp)

            if hit:
                self.close_position(coin, hit[1], reason=hit[0])

    # ── 平仓 ────────────────────────────────────────────────────
    def close_position(self, coin: str, raw_price: float, reason: str) -> Optional[dict]:
        pos = self.state["positions"].pop(coin, None)
        if not pos:
            return None
        direction = pos["direction"]
        fill = raw_price * (1 - self.slippage) if direction == "long" else raw_price * (1 + self.slippage)
        entry, notional = pos["entry_price"], pos["notional"]
        pnl_pct = (fill - entry) / entry if direction == "long" else (entry - fill) / entry
        gross = notional * pnl_pct
        exit_fee = notional * self.fee
        net = gross - exit_fee - pos.get("entry_fee", 0)
        # entry_fee 已在开仓时从 cash 扣除，这里只加 gross - exit_fee
        self.state["cash"] += gross - exit_fee

        record = {
            **pos,
            "coin": coin,
            "exit_price": round(fill, 6),
            "exit_reason": reason,
            "closed_at": datetime.now(timezone.utc).isoformat(),
            "gross_pnl_usd": round(gross, 2),
            "net_pnl_usd": round(net, 2),
            "net_pnl_pct": round(net / notional * 100, 3) if notional else 0,
        }
        self._save_state()
        self._log_trade(record)
        self.risk.on_trade_closed(net, self.equity({coin: raw_price}))
        emoji = "🟢" if net > 0 else "🔴"
        logger.info(
            f"[纸面交易] {emoji} 平仓 {coin} {direction} @ {fill:.4f} ({reason}) | "
            f"净盈亏=${net:.2f} ({record['net_pnl_pct']}%)"
        )
        return record

    # ── 账户 ────────────────────────────────────────────────────
    def equity(self, prices: Optional[dict[str, float]] = None) -> float:
        eq = self.state["cash"]
        for coin, pos in self.state["positions"].items():
            price = (prices or {}).get(coin)
            if price:
                pnl_pct = (price - pos["entry_price"]) / pos["entry_price"]
                if pos["direction"] == "short":
                    pnl_pct = -pnl_pct
                eq += pos["notional"] * pnl_pct
        return eq

    def summary(self, prices: Optional[dict[str, float]] = None) -> dict:
        eq = self.equity(prices)
        init = self.state.get("initial_capital", eq)
        return {
            "mode": "paper",
            "equity": round(eq, 2),
            "cash": round(self.state["cash"], 2),
            "return_pct": round((eq - init) / init * 100, 2) if init else 0,
            "open_positions": {
                c: {k: v for k, v in p.items() if k != "entry_fee"}
                for c, p in self.state["positions"].items()
            },
            "risk": self.risk.snapshot(),
        }
