"""
策略回测引擎 V3.1（重写）

与旧版的关键区别：
1. 与实盘完全同一条评分代码路径（IndicatorCalculator.calculate_composite_score），
   不再有"回测专用"的评分逻辑。
2. 移除"用RSI冒充恐惧贪婪指数"的循环论证——情绪/资金/基本面数据要么传入
   真实历史序列，要么该维度不参与评分（权重自动归一化）。
3. 成本诚实：手续费 + 滑点在开仓和平仓各计一次。
4. 止损/止盈用K线 high/low 盘中检查（保守假设：同一根K线先触发止损）。
5. 阈值与实盘 settings 一致（也可覆盖），并提供简单的 train/test 切分工具
   防止全样本调参过拟合。

数据准备（可用 backtest/data_loader 或自备）：
- price_df:   DataFrame[open,high,low,close,volume]，DatetimeIndex（UTC），真实K线
- funding_df: 可选 DataFrame[rate]，DatetimeIndex，8小时粒度（Binance历史费率）
- fgi_df:     可选 DataFrame[value]，DatetimeIndex，日粒度（alternative.me历史）
"""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional
import pandas as pd
from loguru import logger

from indicators.calculator import TechnicalIndicators, IndicatorCalculator
from config.settings import settings


@dataclass
class BacktestConfig:
    start_date: datetime
    end_date: datetime
    coin_id: str = "BTC"
    initial_capital: float = 10000.0
    # 成本（单边）：吃单费率 + 滑点。默认按 Binance 现货普通用户 0.1% + 0.05% 滑点
    fee_rate: float = 0.001
    slippage_rate: float = 0.0005
    position_mode: str = "signal_strength"   # signal_strength | fixed
    fixed_position_pct: float = 0.10
    max_position_pct: float = 0.25           # 单笔仓位上限
    stop_loss_pct: float = 0.05
    take_profit_pct: float = 0.10
    allow_short: bool = True                 # 现货实盘应设 False
    # 阈值默认取实盘 settings，保证测的就是线上那套
    buy_threshold: float = None
    sell_threshold: float = None
    indicator_window: int = 120              # 指标计算窗口（根）

    def __post_init__(self):
        if self.buy_threshold is None:
            self.buy_threshold = settings.buy_threshold
        if self.sell_threshold is None:
            self.sell_threshold = settings.sell_threshold


@dataclass
class BacktestReport:
    config: BacktestConfig
    total_return_pct: float = 0.0
    annualized_return_pct: float = 0.0
    max_drawdown_pct: float = 0.0
    sharpe_ratio: float = 0.0
    signal_win_rate: float = 0.0             # 扣除全部成本后的净胜率
    profit_loss_ratio: float = 0.0
    expectancy_pct: float = 0.0              # 每笔交易的平均净收益%（对仓位）
    max_consecutive_losses: int = 0
    avg_signals_per_day: float = 0.0
    total_signals: int = 0
    winning_trades: int = 0
    losing_trades: int = 0
    total_costs_paid: float = 0.0            # 手续费+滑点合计
    benchmark_return_pct: float = 0.0        # 买入持有基准
    alpha: float = 0.0
    regime_breakdown: dict = field(default_factory=dict)  # 按regime分层的胜率
    equity_curve: list = field(default_factory=list)
    signal_marks: list = field(default_factory=list)
    trades: list = field(default_factory=list)


def _asof_value(df: Optional[pd.DataFrame], ts, col: str):
    """取 ts 时刻之前最近一条记录的值（避免未来数据泄漏）"""
    if df is None or df.empty:
        return None
    try:
        sub = df.loc[:ts]
        if sub.empty:
            return None
        return float(sub[col].iloc[-1])
    except Exception:
        return None


class BacktestEngine:
    def __init__(self, strategy_cfg=None):
        self.indicator_calc = IndicatorCalculator(strategy_cfg)

    async def run(
        self,
        config: BacktestConfig,
        price_df: pd.DataFrame,
        funding_df: Optional[pd.DataFrame] = None,
        fgi_df: Optional[pd.DataFrame] = None,
    ) -> BacktestReport:
        logger.info(
            f"开始回测: {config.coin_id} | {config.start_date.date()} ~ {config.end_date.date()} "
            f"| 成本(单边)={((config.fee_rate + config.slippage_rate) * 100):.3f}%"
        )
        df = price_df[
            (price_df.index >= config.start_date) & (price_df.index <= config.end_date)
        ].copy()

        window = config.indicator_window
        if len(df) < window + 10:
            raise ValueError(f"历史数据不足：{len(df)} 条，至少需要 {window + 10} 条真实K线")

        report = BacktestReport(config=config)
        capital = config.initial_capital
        position = None
        consecutive_losses = 0
        max_consecutive_losses = 0
        equity_curve, signal_marks, all_trades = [], [], []
        regime_stats: dict[str, dict] = {}

        for i in range(window, len(df)):
            window_df = df.iloc[i - window: i + 1]
            bar = df.iloc[i]
            ts = df.index[i]
            close = float(bar["close"])
            high = float(bar.get("high", close))
            low = float(bar.get("low", close))

            # ── 持仓管理：先用本根K线的 high/low 检查止损止盈 ─────────
            if position is not None:
                entry = position["entry_price"]
                direction = position["direction"]
                exit_price, exit_reason = None, None

                if direction == "long":
                    sl_price = entry * (1 - config.stop_loss_pct)
                    tp_price = entry * (1 + config.take_profit_pct)
                    if low <= sl_price:                       # 保守：先查止损
                        exit_price, exit_reason = sl_price, "stop_loss"
                    elif high >= tp_price:
                        exit_price, exit_reason = tp_price, "take_profit"
                else:
                    sl_price = entry * (1 + config.stop_loss_pct)
                    tp_price = entry * (1 - config.take_profit_pct)
                    if high >= sl_price:
                        exit_price, exit_reason = sl_price, "stop_loss"
                    elif low <= tp_price:
                        exit_price, exit_reason = tp_price, "take_profit"

                # 反向信号平仓在下方评分后处理；这里只处理 SL/TP
                if exit_price is not None:
                    capital, closed = self._close_position(
                        position, exit_price, ts, exit_reason, capital, config, report
                    )
                    all_trades.append(closed)
                    if closed["net_pnl_usd"] > 0:
                        consecutive_losses = 0
                    else:
                        consecutive_losses += 1
                        max_consecutive_losses = max(max_consecutive_losses, consecutive_losses)
                    self._record_regime(regime_stats, closed)
                    position = None

            # ── 评分（与实盘同一路径）────────────────────────────────
            tech = TechnicalIndicators.calculate(window_df)
            tech["current_price"] = close

            rate = _asof_value(funding_df, ts, "rate")
            funding_data = {"funding_rate": rate, "funding_rate_source": "real"} if rate is not None else {}

            fgi = _asof_value(fgi_df, ts, "value")
            sentiment_data = {"llm_confidence": 1.0}
            if fgi is not None:
                sentiment_data["fear_greed_index"] = fgi

            bundle = self.indicator_calc.calculate_composite_score(
                technical_indicators=tech,
                funding_data=funding_data,
                sentiment_data=sentiment_data,
                fundamental_data={},
                current_price=close,
            )
            composite = bundle.composite
            regime = bundle.regime

            # ── 反向信号平仓 ────────────────────────────────────────
            if position is not None:
                opposite = (
                    (position["direction"] == "long" and composite >= config.sell_threshold) or
                    (position["direction"] == "short" and composite <= config.buy_threshold)
                )
                if opposite:
                    capital, closed = self._close_position(
                        position, close, ts, "opposite_signal", capital, config, report
                    )
                    all_trades.append(closed)
                    if closed["net_pnl_usd"] > 0:
                        consecutive_losses = 0
                    else:
                        consecutive_losses += 1
                        max_consecutive_losses = max(max_consecutive_losses, consecutive_losses)
                    self._record_regime(regime_stats, closed)
                    position = None

            # ── 开新仓 ──────────────────────────────────────────────
            if position is None:
                direction = None
                if composite <= config.buy_threshold:
                    direction = "long"
                    strength = (config.buy_threshold - composite) / max(config.buy_threshold, 1)
                elif composite >= config.sell_threshold and config.allow_short:
                    direction = "short"
                    strength = (composite - config.sell_threshold) / max(100 - config.sell_threshold, 1)

                if direction:
                    if config.position_mode == "fixed":
                        pos_pct = config.fixed_position_pct
                    else:
                        pos_pct = min(config.max_position_pct, max(0.05, strength * config.max_position_pct))
                    # 开仓成本：滑点体现在成交价，费率体现在现金扣减
                    fill = close * (1 + config.slippage_rate) if direction == "long" else close * (1 - config.slippage_rate)
                    notional = capital * pos_pct
                    fee = notional * config.fee_rate
                    capital -= fee
                    report.total_costs_paid += fee + notional * config.slippage_rate
                    position = {
                        "open_time": ts, "direction": direction, "entry_price": fill,
                        "position_pct": pos_pct, "notional": notional,
                        "signal_score": composite, "regime": regime,
                    }
                    signal_marks.append({
                        "ts": ts.isoformat(), "price": close,
                        "type": "BUY" if direction == "long" else "SELL",
                        "score": round(composite, 1), "regime": regime,
                    })
                    report.total_signals += 1

            # ── 净值曲线（每根K线都记，含浮动盈亏）────────────────────
            equity = capital
            if position is not None:
                entry, notional = position["entry_price"], position["notional"]
                pnl_pct = (close - entry) / entry if position["direction"] == "long" else (entry - close) / entry
                equity += notional * pnl_pct
            equity_curve.append({
                "ts": ts.isoformat(), "equity": round(equity, 2), "price": round(close, 4),
            })

        # 期末强制平仓
        if position is not None:
            close = float(df.iloc[-1]["close"])
            capital, closed = self._close_position(
                position, close, df.index[-1], "end_of_backtest", capital, config, report
            )
            all_trades.append(closed)
            self._record_regime(regime_stats, closed)

        self._finalize_report(report, config, df, capital, all_trades,
                              equity_curve, signal_marks, max_consecutive_losses, regime_stats)
        return report

    # ── 平仓与统计 ──────────────────────────────────────────────
    def _close_position(self, position, raw_exit_price, ts, reason, capital, config, report):
        direction = position["direction"]
        entry = position["entry_price"]
        notional = position["notional"]
        # 平仓滑点
        exit_price = raw_exit_price * (1 - config.slippage_rate) if direction == "long" \
            else raw_exit_price * (1 + config.slippage_rate)
        pnl_pct = (exit_price - entry) / entry if direction == "long" else (entry - exit_price) / entry
        gross = notional * pnl_pct
        exit_fee = notional * config.fee_rate
        net = gross - exit_fee
        capital += net
        report.total_costs_paid += exit_fee + notional * config.slippage_rate

        closed = {
            **position,
            "close_time": ts, "exit_price": round(exit_price, 6), "exit_reason": reason,
            "gross_pnl_usd": round(gross, 2), "net_pnl_usd": round(net, 2),
            "net_pnl_pct": round(net / notional * 100, 3) if notional else 0,
        }
        closed["open_time"] = closed["open_time"].isoformat() if hasattr(closed["open_time"], "isoformat") else closed["open_time"]
        closed["close_time"] = ts.isoformat() if hasattr(ts, "isoformat") else ts

        if net > 0:
            report.winning_trades += 1
        else:
            report.losing_trades += 1
        return capital, closed

    @staticmethod
    def _record_regime(stats: dict, trade: dict):
        r = trade.get("regime", "unknown")
        s = stats.setdefault(r, {"trades": 0, "wins": 0, "net_pnl": 0.0})
        s["trades"] += 1
        s["wins"] += 1 if trade["net_pnl_usd"] > 0 else 0
        s["net_pnl"] += trade["net_pnl_usd"]

    def _finalize_report(self, report, config, df, capital, all_trades,
                         equity_curve, signal_marks, max_consec, regime_stats):
        days = max(1, (config.end_date - config.start_date).days)
        report.total_return_pct = round((capital - config.initial_capital) / config.initial_capital * 100, 2)
        report.annualized_return_pct = round(
            ((1 + report.total_return_pct / 100) ** (365 / days) - 1) * 100, 2
        )

        if equity_curve:
            equities = [e["equity"] for e in equity_curve]
            peak, max_dd = equities[0], 0.0
            for eq in equities:
                peak = max(peak, eq)
                if peak > 0:
                    max_dd = max(max_dd, (peak - eq) / peak)
            report.max_drawdown_pct = round(max_dd * 100, 2)

            returns = pd.Series(equities).pct_change().dropna()
            if len(returns) > 1 and returns.std() > 0:
                # 按K线周期年化
                bars_per_year = _bars_per_year(df)
                report.sharpe_ratio = round(
                    float(returns.mean() / returns.std()) * (bars_per_year ** 0.5), 2
                )

        closed = report.winning_trades + report.losing_trades
        report.signal_win_rate = round(report.winning_trades / closed * 100, 1) if closed else 0.0

        wins = [t["net_pnl_usd"] for t in all_trades if t["net_pnl_usd"] > 0]
        losses = [abs(t["net_pnl_usd"]) for t in all_trades if t["net_pnl_usd"] <= 0]
        avg_win = sum(wins) / len(wins) if wins else 0
        avg_loss = sum(losses) / len(losses) if losses else 0
        report.profit_loss_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 else 0.0
        if all_trades:
            report.expectancy_pct = round(
                sum(t["net_pnl_pct"] for t in all_trades) / len(all_trades), 3
            )
        report.max_consecutive_losses = max_consec
        report.avg_signals_per_day = round(report.total_signals / days, 2)

        if len(df) >= 2:
            fp, lp = float(df.iloc[0]["close"]), float(df.iloc[-1]["close"])
            report.benchmark_return_pct = round((lp - fp) / fp * 100, 2)
        report.alpha = round(report.total_return_pct - report.benchmark_return_pct, 2)

        for r, s in regime_stats.items():
            s["win_rate"] = round(s["wins"] / s["trades"] * 100, 1) if s["trades"] else 0
            s["net_pnl"] = round(s["net_pnl"], 2)
        report.regime_breakdown = regime_stats

        # 净值曲线降采样（前端渲染用）
        step = max(1, len(equity_curve) // 500)
        report.equity_curve = equity_curve[::step]
        report.signal_marks = signal_marks
        report.trades = all_trades

        logger.info(
            f"回测完成: 净收益={report.total_return_pct}% | 基准={report.benchmark_return_pct}% "
            f"| 净胜率={report.signal_win_rate}% | 期望={report.expectancy_pct}%/笔 "
            f"| 回撤={report.max_drawdown_pct}% | 夏普={report.sharpe_ratio} "
            f"| 成本合计=${report.total_costs_paid:.0f} | regime分层={report.regime_breakdown}"
        )


def train_test_split_dates(start: datetime, end: datetime, train_ratio: float = 0.7):
    """
    简单的时间序列切分：前 train_ratio 用于调参，后 (1-train_ratio) 只做一次验证。
    用法：在 train 区间跑参数网格选最优，再用同一组参数跑 test 区间；
    只有 test 区间的结果才有参考意义。
    """
    total = (end - start).total_seconds()
    split = start + pd.Timedelta(seconds=total * train_ratio)
    return (start, split), (split, end)


def _bars_per_year(df: pd.DataFrame) -> float:
    if len(df) < 2:
        return 365.0
    try:
        median_gap = pd.Series(df.index).diff().median()
        seconds = median_gap.total_seconds()
        if seconds <= 0:
            return 365.0
        return 365 * 24 * 3600 / seconds
    except Exception:
        return 365.0
