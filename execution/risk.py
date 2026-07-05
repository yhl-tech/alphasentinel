"""
风控层（V3.1 新增）
位于「信号引擎」和「任何执行器（纸面/实盘）」之间的确定性闸门。
原则：
- LLM 和评分引擎永远不直接触碰下单接口，所有单必须过这里
- 宁可漏单，不可超限
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone, date
from typing import Optional
from loguru import logger


@dataclass
class RiskConfig:
    max_position_pct: float = 0.05        # 单笔仓位占总资金上限（默认5%，刻意保守）
    max_open_positions: int = 3           # 最大同时持仓数
    max_daily_loss_pct: float = 0.03      # 单日最大亏损（触发后当日熔断）
    max_total_drawdown_pct: float = 0.15  # 总回撤熔断（触发后永久停止，需人工重置）
    min_order_usd: float = 10.0
    max_order_usd: float = 500.0          # 单笔美元上限（实盘早期强烈建议保持很小）
    allow_short: bool = False             # 现货默认禁止做空


@dataclass
class RiskState:
    initial_capital: float = 0.0
    peak_equity: float = 0.0
    daily_realized_pnl: float = 0.0
    daily_anchor_date: Optional[str] = None
    killed_today: bool = False
    killed_permanently: bool = False
    kill_reason: str = ""


class RiskManager:
    def __init__(self, config: RiskConfig, initial_capital: float):
        self.cfg = config
        self.state = RiskState(
            initial_capital=initial_capital,
            peak_equity=initial_capital,
            daily_anchor_date=date.today().isoformat(),
        )

    # ── 每日重置 ────────────────────────────────────────────────
    def _roll_day(self):
        today = date.today().isoformat()
        if self.state.daily_anchor_date != today:
            self.state.daily_anchor_date = today
            self.state.daily_realized_pnl = 0.0
            self.state.killed_today = False

    # ── 下单前检查 ──────────────────────────────────────────────
    def check_order(
        self,
        direction: str,
        order_usd: float,
        equity: float,
        open_positions: int,
    ) -> tuple[bool, str]:
        """返回 (allowed, reason)"""
        self._roll_day()

        if self.state.killed_permanently:
            return False, f"总回撤熔断已触发（{self.state.kill_reason}），需人工重置"
        if self.state.killed_today:
            return False, "单日亏损熔断已触发，今日停止开仓"
        if direction == "short" and not self.cfg.allow_short:
            return False, "现货模式禁止做空"
        if open_positions >= self.cfg.max_open_positions:
            return False, f"已达最大持仓数 {self.cfg.max_open_positions}"
        if order_usd < self.cfg.min_order_usd:
            return False, f"低于最小下单额 ${self.cfg.min_order_usd}"
        if order_usd > self.cfg.max_order_usd:
            return False, f"超过单笔上限 ${self.cfg.max_order_usd}"
        if equity > 0 and order_usd / equity > self.cfg.max_position_pct + 1e-9:
            return False, f"超过单笔仓位比例上限 {self.cfg.max_position_pct*100:.0f}%"
        return True, "ok"

    # ── 成交后回报 ──────────────────────────────────────────────
    def on_trade_closed(self, net_pnl_usd: float, equity: float):
        self._roll_day()
        self.state.daily_realized_pnl += net_pnl_usd
        self.state.peak_equity = max(self.state.peak_equity, equity)

        # 单日熔断
        daily_loss_limit = self.state.peak_equity * self.cfg.max_daily_loss_pct
        if self.state.daily_realized_pnl <= -daily_loss_limit:
            self.state.killed_today = True
            logger.warning(
                f"🛑 风控：单日亏损 ${-self.state.daily_realized_pnl:.2f} "
                f"达到 {self.cfg.max_daily_loss_pct*100:.0f}% 上限，今日停止开仓"
            )

        # 总回撤熔断
        if self.state.peak_equity > 0:
            dd = (self.state.peak_equity - equity) / self.state.peak_equity
            if dd >= self.cfg.max_total_drawdown_pct:
                self.state.killed_permanently = True
                self.state.kill_reason = f"总回撤 {dd*100:.1f}%"
                logger.critical(f"🛑🛑 风控：{self.state.kill_reason} 触发永久熔断，停止全部交易")

    def snapshot(self) -> dict:
        return {
            "daily_realized_pnl": round(self.state.daily_realized_pnl, 2),
            "peak_equity": round(self.state.peak_equity, 2),
            "killed_today": self.state.killed_today,
            "killed_permanently": self.state.killed_permanently,
            "kill_reason": self.state.kill_reason,
        }
