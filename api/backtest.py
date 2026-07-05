"""
回测API路由
PRD V3.0 第10章「策略回测模块」
"""
from datetime import datetime, timezone, timedelta
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, desc
import asyncio
import uuid

from storage.database import get_db
from storage.models import IndicatorsSnapshot, PriceHistory, StrategyConfig
from backtest.engine import BacktestEngine, BacktestConfig

router = APIRouter(prefix="/api/backtest", tags=["Backtest"])

# 回测任务状态（内存存储，简单实现）
_backtest_jobs: dict = {}


class BacktestRequest(BaseModel):
    coin_id: str = Field("BTC", description="回测币种")
    start_date: str = Field(..., description="开始日期 YYYY-MM-DD")
    end_date: str = Field(..., description="结束日期 YYYY-MM-DD")
    fee_rate: float = Field(0.001, ge=0, le=0.01, description="手续费率")
    slippage_rate: float = Field(0.0005, ge=0, le=0.005, description="滑点")
    buy_threshold: float = Field(25.0, ge=5, le=45)
    sell_threshold: float = Field(75.0, ge=55, le=95)
    weight_technical: float = Field(0.40)
    weight_funding: float = Field(0.30)
    weight_sentiment: float = Field(0.20)
    weight_fundamental: float = Field(0.10)
    stop_loss_pct: float = Field(0.05, ge=0.01, le=0.30)
    take_profit_pct: float = Field(0.10, ge=0.02, le=0.50)
    fixed_position_pct: float = Field(0.30, ge=0.05, le=1.0)


@router.post("/run")
async def run_backtest(
    req: BacktestRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """提交回测任务（异步执行）"""
    # 验证权重
    total = req.weight_technical + req.weight_funding + req.weight_sentiment + req.weight_fundamental
    if abs(total - 1.0) > 0.01:
        raise HTTPException(400, f"权重之和必须=1.0，当前={total:.3f}")

    job_id = str(uuid.uuid4())[:8]
    _backtest_jobs[job_id] = {"status": "running", "progress": 0, "result": None}

    background_tasks.add_task(_run_backtest_task, job_id, req, db)

    return {"job_id": job_id, "status": "running", "message": "回测已提交，请轮询 /api/backtest/result/{job_id}"}


@router.get("/result/{job_id}")
async def get_backtest_result(job_id: str):
    """查询回测结果"""
    job = _backtest_jobs.get(job_id)
    if not job:
        raise HTTPException(404, "回测任务不存在")
    return job


@router.get("/history")
async def get_backtest_history():
    """查看历史回测记录"""
    history = [
        {"job_id": jid, "status": j["status"], "coin_id": j.get("coin_id", "?"),
         "total_return": j["result"]["total_return_pct"] if j.get("result") else None}
        for jid, j in _backtest_jobs.items()
    ]
    return {"history": list(reversed(history[-20:]))}


async def _run_backtest_task(job_id: str, req: BacktestRequest, db: AsyncSession):
    """后台执行回测（V3.1: 直接拉取真实K线/历史资金费率/FGI，与实盘同一评分路径）"""
    try:
        start_dt = datetime.fromisoformat(req.start_date).replace(tzinfo=timezone.utc)
        end_dt = datetime.fromisoformat(req.end_date).replace(
            hour=23, minute=59, tzinfo=timezone.utc
        )

        from backtest.data_loader import load_backtest_data
        from config.settings import settings

        price_df, funding_df, fgi_df = await load_backtest_data(
            req.coin_id.upper(), start_dt, end_dt, interval=settings.kline_interval
        )

        if len(price_df) < 130:
            _backtest_jobs[job_id] = {
                "status": "failed",
                "error": f"真实K线不足（{len(price_df)}根），请扩大时间范围",
                "coin_id": req.coin_id,
            }
            return

        # 权重覆盖：基于实盘settings复制一份，只改本次请求的字段
        strategy_cfg = settings.model_copy(update={
            "weight_technical": req.weight_technical,
            "weight_funding": req.weight_funding,
            "weight_sentiment": req.weight_sentiment,
            "weight_fundamental": req.weight_fundamental,
        })

        config = BacktestConfig(
            coin_id=req.coin_id.upper(),
            start_date=start_dt,
            end_date=end_dt,
            fee_rate=req.fee_rate,
            slippage_rate=req.slippage_rate,
            buy_threshold=req.buy_threshold,
            sell_threshold=req.sell_threshold,
            stop_loss_pct=req.stop_loss_pct,
            take_profit_pct=req.take_profit_pct,
            fixed_position_pct=req.fixed_position_pct,
        )
        engine = BacktestEngine(strategy_cfg)
        report = await engine.run(config, price_df, funding_df=funding_df, fgi_df=fgi_df)

        _backtest_jobs[job_id] = {
            "status": "completed",
            "coin_id": req.coin_id,
            "result": {
                "total_signals": report.total_signals,
                "winning_trades": report.winning_trades,
                "losing_trades": report.losing_trades,
                "win_rate_pct": report.signal_win_rate,
                "expectancy_pct_per_trade": report.expectancy_pct,
                "total_return_pct": report.total_return_pct,
                "annual_return_pct": report.annualized_return_pct,
                "benchmark_return_pct": report.benchmark_return_pct,
                "alpha": report.alpha,
                "max_drawdown_pct": report.max_drawdown_pct,
                "sharpe_ratio": report.sharpe_ratio,
                "profit_loss_ratio": report.profit_loss_ratio,
                "max_losing_streak": report.max_consecutive_losses,
                "signal_frequency_per_day": report.avg_signals_per_day,
                "total_costs_paid_usd": round(report.total_costs_paid, 2),
                "regime_breakdown": report.regime_breakdown,
                "equity_curve": report.equity_curve[-200:],
                "trades": report.trades[-50:],
                "note": "净胜率已扣除手续费+滑点；请重点看 expectancy 和 regime_breakdown，"
                        "并使用 train/test 切分避免过拟合（backtest.engine.train_test_split_dates）",
            }
        }

    except Exception as e:
        import traceback
        _backtest_jobs[job_id] = {
            "status": "failed",
            "error": f"{e}",
            "trace": traceback.format_exc()[-1500:],
            "coin_id": req.coin_id,
        }
