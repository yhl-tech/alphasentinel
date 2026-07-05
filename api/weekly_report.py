"""
周报生成与信号质量分析
PRD V3.0 第7.3章「用户反馈闭环」
- 每周日自动生成信号质量报告
- 胜率<40%触发策略退化预警
- 盈亏比统计
"""
from datetime import datetime, timezone, timedelta
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, and_, desc
import numpy as np

from storage.database import get_db
from storage.models import Signal, UserFeedback, PushLog
from push.notifier import push_manager

router = APIRouter(prefix="/api/report", tags=["Reports"])


@router.get("/weekly")
async def get_weekly_report(
    weeks_ago: int = 0,
    db: AsyncSession = Depends(get_db),
):
    """
    获取周信号质量报告
    PRD 7.3：每周日自动运行，计算信号胜率/盈亏比/优化建议
    """
    now = datetime.now(timezone.utc)
    week_start = now - timedelta(days=now.weekday() + 7 * weeks_ago + 7)
    week_end = week_start + timedelta(days=7)

    # 查询该周有反馈的信号
    result = await db.execute(
        select(Signal, UserFeedback)
        .join(UserFeedback, Signal.id == UserFeedback.signal_id)
        .where(and_(
            Signal.created_at >= week_start,
            Signal.created_at < week_end,
        ))
    )
    rows = result.all()

    # 该周所有信号（包含无反馈的）
    all_sigs = await db.execute(
        select(Signal).where(and_(
            Signal.created_at >= week_start,
            Signal.created_at < week_end,
        ))
    )
    all_signals = all_sigs.scalars().all()

    if not rows:
        return {
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "total_signals": len(all_signals),
            "feedback_count": 0,
            "message": "本周暂无用户反馈数据",
            "by_type": {},
            "degradation_warning": False,
        }

    # 按信号类型分组统计
    by_type: dict = {}
    for sig, fb in rows:
        t = sig.signal_type
        if t not in by_type:
            by_type[t] = {
                "count": 0, "executed": 0,
                "pnl_pcts": [], "win": 0, "loss": 0
            }
        by_type[t]["count"] += 1
        if fb.action in ("executed_long", "executed_short"):
            by_type[t]["executed"] += 1
            if fb.pnl_pct is not None:
                by_type[t]["pnl_pcts"].append(fb.pnl_pct)
                if fb.pnl_pct > 0:
                    by_type[t]["win"] += 1
                else:
                    by_type[t]["loss"] += 1

    # 计算各类型指标
    type_stats = {}
    degradation_signals = []
    for stype, data in by_type.items():
        pnls = data["pnl_pcts"]
        win_rate = data["win"] / data["executed"] * 100 if data["executed"] > 0 else None
        avg_win = np.mean([p for p in pnls if p > 0]) if any(p > 0 for p in pnls) else 0
        avg_loss = abs(np.mean([p for p in pnls if p <= 0])) if any(p <= 0 for p in pnls) else 0.001
        pl_ratio = round(avg_win / avg_loss, 2) if avg_loss > 0 and avg_win > 0 else None
        avg_pnl = round(np.mean(pnls), 2) if pnls else None

        type_stats[stype] = {
            "count": data["count"],
            "executed": data["executed"],
            "win_count": data["win"],
            "loss_count": data["loss"],
            "win_rate_pct": round(win_rate, 1) if win_rate is not None else None,
            "profit_loss_ratio": pl_ratio,
            "avg_pnl_pct": avg_pnl,
        }

        # 策略退化预警（PRD 7.3：胜率<40%触发警告）
        if win_rate is not None and win_rate < 40 and data["executed"] >= 3:
            degradation_signals.append({
                "signal_type": stype,
                "win_rate": win_rate,
                "suggestion": f"{stype}信号胜率仅{win_rate:.0f}%，建议调高置信度阈值或调整该维度权重"
            })

    # 整体统计
    total_executed = sum(d["executed"] for d in by_type.values())
    all_pnls = [p for d in by_type.values() for p in d["pnl_pcts"]]
    overall_win_rate = (
        sum(d["win"] for d in by_type.values()) / total_executed * 100
        if total_executed > 0 else None
    )

    return {
        "week_start": week_start.date().isoformat(),
        "week_end": week_end.date().isoformat(),
        "total_signals": len(all_signals),
        "feedback_count": len(rows),
        "feedback_rate_pct": round(len(rows) / len(all_signals) * 100, 1) if all_signals else 0,
        "total_executed": total_executed,
        "overall_win_rate_pct": round(overall_win_rate, 1) if overall_win_rate is not None else None,
        "overall_avg_pnl_pct": round(np.mean(all_pnls), 2) if all_pnls else None,
        "by_type": type_stats,
        "degradation_warning": len(degradation_signals) > 0,
        "degradation_signals": degradation_signals,
        "optimization_suggestions": _generate_suggestions(type_stats, degradation_signals),
    }


@router.get("/push-stats")
async def get_push_stats(
    days: int = 7,
    db: AsyncSession = Depends(get_db),
):
    """推送统计（成功率、各通道分布）"""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    result = await db.execute(
        select(PushLog).where(PushLog.sent_at >= since)
    )
    logs = result.scalars().all()

    total = len(logs)
    by_channel = {}
    by_status = {}
    for log in logs:
        by_channel[log.channel] = by_channel.get(log.channel, 0) + 1
        by_status[log.status] = by_status.get(log.status, 0) + 1

    return {
        "period_days": days,
        "total_pushes": total,
        "by_channel": by_channel,
        "by_status": by_status,
        "success_rate_pct": round(by_status.get("sent", 0) / total * 100, 1) if total > 0 else 0,
    }


@router.post("/weekly/push")
async def push_weekly_report(
    db: AsyncSession = Depends(get_db),
):
    """手动触发周报推送"""
    report_data = await get_weekly_report(weeks_ago=0, db=db)
    report_text = _format_weekly_report(report_data)
    results = await push_manager.push_daily_report(report_text)
    return {"pushed": results, "report_preview": report_text[:500]}


def _generate_suggestions(type_stats: dict, degradations: list) -> list[str]:
    """生成策略优化建议"""
    suggestions = []
    for deg in degradations:
        suggestions.append(deg["suggestion"])

    # 整体建议
    buy_stats = type_stats.get("STRONG_BUY") or type_stats.get("BUY")
    if buy_stats and buy_stats.get("win_rate_pct", 50) > 65:
        suggestions.append("✅ 买入信号表现良好，可考虑适当降低买入阈值以捕获更多机会")

    sell_stats = type_stats.get("STRONG_SELL") or type_stats.get("SELL")
    if sell_stats and sell_stats.get("profit_loss_ratio", 0) and sell_stats["profit_loss_ratio"] > 2:
        suggestions.append("✅ 卖出信号盈亏比优秀，当前策略在做空方向表现出色")

    if not suggestions:
        suggestions.append("📊 本周信号质量稳定，继续保持当前策略参数")

    return suggestions


def _format_weekly_report(data: dict) -> str:
    """格式化周报文本"""
    warn_str = ""
    if data.get("degradation_warning"):
        sigs = data.get("degradation_signals", [])
        warn_str = "\n⚠️ **策略退化预警：**\n" + "\n".join(f"• {s['suggestion']}" for s in sigs)

    sugs = data.get("optimization_suggestions", [])
    sug_str = "\n".join(f"• {s}" for s in sugs) if sugs else "• 暂无优化建议"

    by_type = data.get("by_type", {})
    type_str = ""
    for stype, stats in by_type.items():
        wr = f"{stats['win_rate_pct']}%" if stats.get("win_rate_pct") is not None else "N/A"
        pl = f"{stats['profit_loss_ratio']}" if stats.get("profit_loss_ratio") else "N/A"
        type_str += f"\n  {stype}: 执行{stats['executed']}次 | 胜率{wr} | 盈亏比{pl}"

    return f"""📊 **AlphaSentinel 周度信号质量报告**
━━━━━━━━━━━━━━━━━━━━━━
📅 统计周期：{data['week_start']} ~ {data['week_end']}
📈 本周信号总计：{data['total_signals']} 条
✋ 用户反馈：{data['feedback_count']} 条（反馈率{data.get('feedback_rate_pct', 0)}%）
━━━━━━━━━━━━━━━━━━━━━━
🎯 **整体表现：**
   综合胜率：{data.get('overall_win_rate_pct') or 'N/A'}%
   平均盈亏：{data.get('overall_avg_pnl_pct') or 'N/A'}%
**按信号类型：**{type_str or ' 暂无数据'}{warn_str}
━━━━━━━━━━━━━━━━━━━━━━
💡 **优化建议：**
{sug_str}
━━━━━━━━━━━━━━━━━━━━━━
⚠️ 仅供参考，非投资建议"""
