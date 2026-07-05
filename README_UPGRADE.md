# AlphaSentinel V3.1 升级说明

本次升级修复了 V3.0 中会导致信号系统性失真的数学错误和数据质量问题，
统一了回测与实盘的代码路径，并新增了纸面交易/实盘执行层（默认关闭）。

---

## 🔴 升级前必做

1. **轮换所有 API Key。** 旧 `.env`（含 Anthropic、DeepSeek key 和钉钉 secret）
   曾被打包外发，视为已泄露：去 console.anthropic.com、platform.deepseek.com
   和钉钉后台全部作废重建。
2. 以后用 `.env.example` 作模板；`.env`、`logs/`、`__pycache__/` 永远不要打包或提交。
3. 数据库无需迁移（复用 `price_history` 表，用 `source` 字段区分真实K线与旧快照）。
4. `pip install -r requirements.txt`（pandas 之前被误注释，已修复；
   pandas-ta 不再需要）。

---

## 修复清单（按严重程度）

### 1. 数据层：真实K线替代快照拼K线
- **旧问题**：每60秒的现价快照被当K线用，RSI(14) 实际是"14分钟RSI"，
  而止损止盈却按日线幅度（4~10%）设定，时间尺度完全错乱。
- **新方案**：`crawler/binance_data.py` 从 Binance 现货免费端点拉真实 OHLCV
  （`KLINE_INTERVAL` 可配 1h/4h/1d，默认1h），每15分钟增量入库，
  未收盘K线不入库。指标计算优先读真实K线（`_get_price_df`），
  快照仅在K线不足时降级使用。

### 2. 资金面：真实数据替代占位常数
- **旧问题**：Coinglass 爬虫实际抓 CoinGecko，失败时静默降级为常数 0.0001，
  却占综合分 30% 权重；OI 恒为空、爆仓恒为 0 但仍参与评分。
- **新方案**：资金费率主源换成 Binance `/fapi/v1/premiumIndex`（全市场一次拿完），
  OI 用 `/futures/data/openInterestHist`（含24h变化率）。
  所有数据带来源标记，`estimated` / `placeholder` 一律不参与评分。
  内存费率缓存改为每轮重置（旧实现无限 append，均值被历史数据污染）。

### 3. 评分引擎四个数学 bug（`indicators/calculator.py`）
| Bug | 旧行为 | 修复 |
|---|---|---|
| 矛盾折扣方向 | `composite *= 0.7` 让低分BUY信号更极端（方向反了） | 向中性50收缩：`50 + (c-50)*(1-discount)` |
| MACD归一化 | 柱值(美元)×1000，BTC永远饱和、小币恒为0 | 尺度不变：柱值/价格 |
| 资金面权重 | `sum/1.0` 不归一化，数据缺失时分数被压低→系统性偏多 | 按实际存在的权重归一化 |
| RSI反填FGI | 技术面被复制进情绪面（循环论证，矛盾检测失效） | 删除；数据缺失→该维度退出评分并重新归一化权重 |

另外：成交量子项（恒50分占10%权重的纯稀释项）移出权重；
量比仍计算并入库供参考。

### 4. 新增 regime（市场状态）判断
- ADX(14) + MA20斜率 → `trend_up / trend_down / range`。
- 趋势市中均值回归子项（RSI/BB/KDJ）权重减半并向趋势方向偏置
  （可通过 `trend_mr_dampening` / `trend_bias_points` 调节），
  抑制"单边行情里逆势接飞刀"。
- 回测报告新增 `regime_breakdown`：分市况统计胜率——**先看这个再调参**。

### 5. 回测引擎重写（`backtest/engine.py`）
- 与实盘走**同一条** `calculate_composite_score` 路径，不再有回测专用逻辑。
- 阈值默认与实盘 settings 一致（旧版回测25/75、实盘40/60，测的根本不是同一系统）。
- 成本诚实：手续费+滑点开平各计一次；`slippage_rate` 旧版定义了但从未使用。
- 止损止盈用K线 high/low 盘中检查，同根K线保守假设先触发止损。
- 新增 `expectancy_pct`（每笔净期望）与 `train_test_split_dates()` 切分工具：
  在 train 区间调参、test 区间只验证一次，避免全样本过拟合。
- `backtest/data_loader.py`：一行拉齐回测三件套
  （Binance历史K线 + 历史资金费率 + alternative.me FGI全量历史）。
- `/api/backtest` 后台任务改为直接拉真实历史数据（旧实现引用了不存在的字段，
  本就无法运行）。

### 6. 信号事后验证的胜负定义（`_job_verify_signals`）
- **旧定义**："24小时后方向对=赢"——先打掉自己推送的止损再反弹也算赢，
  胜率被系统性高估。
- **新定义**：按推送的 SL/TP 沿价格路径模拟（止损优先），
  未触发则按24h收盘结算，再扣除假设往返成本
  （`assumed_roundtrip_cost_pct`，默认0.3%）后判定盈亏。

### 7. 新增执行层（`execution/`，默认关闭）
```
信号引擎 → RiskManager(确定性风控闸门) → PaperTrader / LiveTrader
```
- **RiskManager**：单笔仓位上限（默认5%）、最大持仓数（3）、
  单日亏损熔断（3%）、总回撤永久熔断（15%）、现货禁止做空、单笔美元上限。
  LLM 和评分引擎永远不直接触碰下单接口。
- **PaperTrader**（`EXECUTION_MODE=paper`）：真实信号+模拟成交（含费用滑点），
  状态存 `data/paper_state.json`（重启不丢），每笔交易写
  `data/paper_trades.jsonl` 可直接用 pandas 分析。
- **LiveTrader**（`EXECUTION_MODE=live`）：ccxt 现货市价单骨架。
  双重开关：还必须 `LIVE_TRADING_CONFIRM=I_UNDERSTAND_THE_RISKS`，
  缺一自动降级纸面。默认单笔上限 $100 量级，请从更小开始。

---

## 建议使用流程

```
1. 启动系统积累数据，观察推送质量（EXECUTION_MODE=off）
2. 用 /api/backtest 或 backtest/data_loader 跑一年历史回测
   → 重点看 expectancy_pct 和 regime_breakdown，用 train/test 切分调参
3. 回测净期望为正 → EXECUTION_MODE=paper 跑 4~8 周
4. 纸面净期望仍为正 → 才考虑极小资金实盘（并先确认当地合规要求）
```

⚠️ **免责声明**：本系统是决策辅助工具，不构成投资建议。加密货币波动极大，
历史回测和纸面表现均不保证未来收益。实盘请只使用你所在司法辖区
合法持牌交易所的现货服务，并只投入可承受完全损失的资金。

## 快速验证

```bash
# 回测（Python交互式）
python -c "
import asyncio
from datetime import datetime, timezone
from backtest.data_loader import load_backtest_data
from backtest.engine import BacktestEngine, BacktestConfig

async def main():
    start = datetime(2025, 7, 1, tzinfo=timezone.utc)
    end = datetime(2026, 6, 30, tzinfo=timezone.utc)
    price, funding, fgi = await load_backtest_data('BTC', start, end, '1h')
    cfg = BacktestConfig(start_date=start, end_date=end, coin_id='BTC')
    report = await BacktestEngine().run(cfg, price, funding, fgi)
    print(f'净收益={report.total_return_pct}% 期望={report.expectancy_pct}%/笔')
    print(f'regime分层={report.regime_breakdown}')

asyncio.run(main())
"
```


---

# V3.2 增量:市场异动扫描器

## 功能
| 探测器 | 规则 | 频率 |
|---|---|---|
| 横盘突破 | 20/30/60天带宽≤25% + 收盘破区间上沿1% + 量能≥3×基线 | 每小时 |
| 急涨/急跌 | 24h≥±10% 或 1h≥±5%,成交额≥$300万,12h冷却 | 每5分钟 |
| 新币生命周期 | 上市≤60天自动跟踪;20~45天窗口内回撤≥25%后放量收复10日新高→「洗盘回升」 | 每6小时 |

- **AI归因**:警报触发后检索48h相关新闻,LLM输出消息面归因;无消息→标记「疑似纯资金推动」
- **动态监控池**:命中自动加入,14天无新异动自动移出(`watchlist_coins`表)
- **事后验证**:每个警报回填触发后24h/72h/7d涨跌,`/api/scanner/stats` 输出每类模式的
  真实平均收益与上涨占比——**「新币洗盘后拉升」按待验证假设处理,让数据回答它是否成立**

## 新接口
- `GET /api/scanner/alerts` 警报流(含验证结果)
- `GET /api/scanner/watchlist` 监控池与新币生命周期
- `GET /api/scanner/stats` 模式有效性统计
- 前端新增「市场扫描」页

## 配置(.env 可覆盖)
`SCAN_ENABLED` / `SCAN_PUSH_ENABLED`,阈值见 `config/settings.py` 的 `scan_*` 项。
API频率已控制:急涨扫描每轮1次全市场ticker+最多8次K线;突破扫描最多40次K线。

⚠️ 扫描警报是异动观察提示,不是买卖建议。小市值币暴涨常伴随拉高出货;
如果 stats 显示某类模式触发后平均收益持续为负,那它就是追高陷阱,应停用。


---

# V3.2.1 生产化补丁

1. **建表迁移解耦**:`storage/database.ensure_schema()` 幂等建表+字段迁移,
   API 与调度器启动时各自调用——先启动哪个进程都不会再缺表。
2. **可选面板鉴权**:设置 `DASHBOARD_TOKEN` 后,所有 `/api/*` 请求需携带
   `X-Auth-Token` 头;前端遇 401 自动弹窗输入并记住。留空则不鉴权(仅限本机)。

## 生产使用清单(自评)
✅ 已具备:全接口对接的前端、错误/空态/加载态、XSS转义、移动端适配、
零外部CDN依赖、令牌鉴权、幂等迁移、40项后端测试+29项前端渲染断言、
风控熔断、密钥不入库。
⚠️ 个人自用级已就绪;若要公网部署还需自行补:HTTPS反代(nginx/caddy)、
数据库定期备份、进程守护(systemd/docker restart)、日志轮转。
本系统定位为单用户决策辅助工具,不适合直接作为多用户商业产品。

---

# V3.2.2 修复(基于真实运行截图)

## 修复的线上500(根因已在本地Postgres+Redis环境复现并验证)
1. **`/api/dashboard` 500** —— 根因是 **Redis 不可达时 dashboard 硬抛异常**。
   你截图里 Redis(Memurai)当时没连上,而 dashboard 是唯一硬依赖 Redis 的读接口,
   所以只有它挂、其他接口正常。现在 dashboard/health 的推送计数改为容错:
   Redis 不可用时降级为 0,接口照常 200。
   → **提醒:确保 Memurai/Redis 服务在跑;即便没跑,面板现在也能用了。**
2. **建表迁移加固** —— `ensure_schema()` 改为「先 create_all 再逐条独立 ALTER」,
   任一迁移语句失败不再毒化事务;关键列缺失会明确报错。
   新增手动迁移工具:`python scripts/migrate.py`。
3. **启动 seeding 警告** —— 补上 `AsyncSessionLocal` 导入,爬虫状态初始化不再告警。
4. **根路径** —— `/` 现在直接返回面板(不必手输 `/ui`)。

## 新功能:手动长期监控(你要求的)
- 「市场扫描」页顶部新增「手动长期监控」卡:输入任意币种代码(PEPE/WIF/ONDO…),
  系统校验其在 Binance 现货真实存在后加入,**永不自动移出**。
- 加入后,调度器每个周期会像对待默认币种一样:拉真实K线 → 算四维指标 →
  出综合评分 → 满足阈值同样推送信号。不再局限于内置的10个币。
- 接口:`POST/GET/DELETE /api/watchlist/manual`。交易所暂时不可达时降级为
  「未校验仍加入」并提示,不会卡住。

## 本轮验证方式
不再靠猜:本地实装 PostgreSQL16 + Redis,真实启动 API 复现了截图中的 dashboard 500,
定位到 Redis 依赖后修复,再次全接口探测均 200;手动监控 add/list/delete 全流程跑通;
40 项后端测试 + 前端渲染断言全绿。
