# 🪙 Project AlphaSentinel · 阿尔法哨兵
> 智能加密货币辅助交易系统 V3.0

---

## 系统架构

```
非小号 / CoinGecko / Coinglass / Whale Alert
         ↓ 数据采集层（Playwright爬虫 + httpx）
    PostgreSQL + Redis + PGVector
         ↓ 分析决策层
    四维指标引擎 + LLM（Claude/DeepSeek）+ RAG
         ↓ 信号合成器（极值检测 + 矛盾折扣）
    L0~L4 分级推送 → 钉钉 / 企业微信
```

---

## 快速开始

### 第一步：配置环境变量

```bash
cp .env.example .env
# 用任意编辑器打开 .env，填写以下配置
```

**必填（至少填一个LLM + 一个推送通道）：**

| 变量名 | 说明 | 获取地址 |
|--------|------|----------|
| `ANTHROPIC_API_KEY` | Claude API Key（深度分析） | console.anthropic.com |
| `DEEPSEEK_API_KEY` | DeepSeek API Key（高频打分，成本低） | platform.deepseek.com |
| `DINGTALK_WEBHOOK` | 钉钉机器人Webhook | 钉钉群 → 群设置 → 机器人 |
| `WECHAT_WEBHOOK` | 企业微信机器人Webhook | 企业微信群 → 添加机器人 |

**推荐填写（完整功能）：**

| 变量名 | 说明 | 成本 |
|--------|------|------|
| `COINGLASS_API_KEY` | 资金费率/OI/爆仓数据 | 免费套餐可用 |
| `WHALE_ALERT_API_KEY` | 链上大额转账监控 | $9.99/月 |
| `GLASSNODE_API_KEY` | NVT/MVRV链上估值指标 | $39/月 |

### 第二步：启动服务

```bash
# 方法A：一键脚本（推荐）
chmod +x scripts/quick_start.sh
./scripts/quick_start.sh

# 方法B：手动启动
docker compose up -d postgres redis    # 先启数据库
sleep 8                                # 等待初始化
docker compose up -d api scheduler     # 再启应用
```

### 第三步：验证运行

```bash
# 1. 检查健康状态
curl http://localhost:8000/health

# 2. 发送测试推送（会发一条测试消息到钉钉/微信）
curl -X POST "http://localhost:8000/api/push/test?channel=dingtalk"

# 3. 查看实时日志
docker compose logs -f scheduler

# 4. 打开API文档
# 浏览器访问 http://localhost:8000/docs
```

---

## 功能详解

### 数据采集任务表

| 任务 | 频率 | 数据源 | 说明 |
|------|------|--------|------|
| 快讯采集 | 每30秒 | 非小号快讯栏目 | 含关键词预分类 |
| 行情数据 | 每60秒 | CoinGecko API | 价格/成交量/市值 |
| 资金费率 | 每5分钟 | Coinglass API | 多交易所聚合均值 |
| 恐惧贪婪 | 每小时 | Alternative.me | 免费，无需Key |
| BTC主导率 | 每5分钟 | CoinGecko | 山寨季信号 |
| 鲸鱼转账 | 每10分钟 | Whale Alert | 大额链上动向 |
| LLM情感打分 | 每5分钟 | DeepSeek | 批量处理未分析新闻 |
| 叙事识别 | 每6小时 | Claude | 板块轮动热点 |
| 每日研判 | 3次/日 | Claude | 08:00/16:00/00:00 |

### 四维评分体系

```
综合评分（0~100）= 技术面 × 40% + 资金面 × 30% + 情绪面 × 20% + 基本面 × 10%
```

| 维度 | 核心指标 | 低分含义 | 高分含义 |
|------|----------|----------|----------|
| 技术面(40%) | RSI/MACD/布林带/均线/量比 | 超卖/底部形态 | 超买/顶部形态 |
| 资金面(30%) | 资金费率/OI/爆仓/ETF流量 | 空头极端/反转机会 | 多头极端/谨慎追多 |
| 情绪面(20%) | 恐惧贪婪/LLM情感均分/叙事热度 | 极度恐惧/底部情绪 | 极度贪婪/顶部情绪 |
| 基本面(10%) | NVT/MVRV/BTC.D/鲸鱼动向 | 链上低估/积累 | 链上高估/泡沫 |

**评分解读：**

| 分值 | 状态 | 建议 |
|------|------|------|
| 0 ~ 15 | 极度超卖 | 历史底部，可考虑轻仓布局 |
| 15 ~ 35 | 谨慎偏空 | 观望为主 |
| 35 ~ 65 | 震荡中性 | 等待方向 |
| 65 ~ 85 | 谨慎偏多 | 分批建仓，设好止损 |
| 85 ~ 100 | 极度超买 | 历史顶部，考虑减仓 |

### LLM 分析四场景

| 场景 | 触发方式 | 使用模型 | 估算成本 |
|------|----------|----------|----------|
| A. 情感打分 | 每条新闻实时触发 | DeepSeek-V3 | ~$0.002/条 |
| B. 矛盾检测 | 技术/情绪评分差 > 30分 | Claude 3.5 Sonnet | ~$0.01/次 |
| C. 叙事识别 | 每6小时定时 | Claude 3.5 Sonnet | ~$0.05/次 |
| D. 每日研判 | 08/16/00点定时 | Claude 3.5 Sonnet | ~$0.08/次 |

**每日LLM总成本估算（监控10个币种，100条新闻/日）：**
- DeepSeek情感打分：100条 × $0.002 = **$0.20**
- Claude分析（矛盾+叙事+日报）：约 **$0.50**
- **日均总成本约 $0.70，月均约 $21**

### 推送级别与模板

**L1 买入信号示例：**
```
🟢🟢 【强烈买入 · L1】BTC/USDT
━━━━━━━━━━━━━━━━━━━━━━
📍 当前价格：$68,001
📊 综合评分：18.5/100
   ├─ 技术面：20.0 | 资金面：15.0
   └─ 情绪面：25.0 | 基本面：30.0
━━━━━━━━━━━━━━━━━━━━━━
🔑 触发指标：
   RSI=26.5 | 资金费率=-0.0095% | 恐惧指数=19
🤖 AI研判：多维指标共振超卖，历史相似情形胜率72%
   置信度：83%
✅ 矛盾检测：无背离，多维度同向
━━━━━━━━━━━━━━━━━━━━━━
💡 建议操作：做多 | 建议仓位：25%
🎯 参考止损：$65,200 | 参考目标：$72,500
━━━━━━━━━━━━━━━━━━━━━━
[✅ 已执行多] [🔻 已执行空] [⏭ 忽略] [⏰ 稍后提醒]
⚠️ 仅供参考，非投资建议。
```

**L0 红色警报示例：**
```
🔴🔴🔴 【红色警报 · L0】系统性风险
━━━━━━━━━━━━━━━━━━━━━━
⚡ BTC | 紧急预警
📊 触发条件：价格5分钟内下跌 6.2%，触发紧急预警
🚨 立即检查仓位，优先止损！
━━━━━━━━━━━━━━━━━━━━━━
⚠️ 此消息每5分钟重复推送，直至你点击「已知晓」
[✅ 已知晓]
```

---

## API 接口文档

| 接口 | 方法 | 说明 |
|------|------|------|
| `/health` | GET | 系统健康检查 |
| `/api/dashboard` | GET | 仪表盘数据（评分热力图+最新信号） |
| `/api/signals` | GET | 历史信号查询（支持筛选） |
| `/api/signals/{id}/feedback` | POST | 提交信号反馈（记录胜率） |
| `/api/strategy` | GET | 查看当前策略配置 |
| `/api/strategy` | PUT | 更新策略配置（热重载） |
| `/api/news` | GET | 快讯列表（含LLM情感分） |
| `/api/indicators/{coin_id}` | GET | 指标历史数据 |
| `/api/performance` | GET | 信号质量统计（胜率/盈亏比） |
| `/api/push/test` | POST | 发送测试推送 |

完整交互文档：http://localhost:8000/docs

---

## 策略热重载

修改策略参数**无需重启系统**，调用API即刻生效：

```bash
# 切换到「资金派」策略（重视资金费率和OI）
curl -X PUT http://localhost:8000/api/strategy \
  -H "Content-Type: application/json" \
  -d '{
    "weight_technical": 0.20,
    "weight_funding": 0.50,
    "weight_sentiment": 0.20,
    "weight_fundamental": 0.10,
    "buy_threshold": 20.0,
    "sell_threshold": 80.0,
    "llm_confidence_min": 0.75,
    "push_min_level": "L1",
    "daily_push_limit": 10,
    "quiet_start_hour": 23,
    "quiet_end_hour": 7,
    "watched_coins": ["BTC", "ETH", "SOL", "BNB", "XRP"]
  }'
```

**内置策略模板（手动复制参数使用）：**

| 模板 | tech | fund | sent | funda | 适用人群 |
|------|------|------|------|-------|----------|
| 技术派 | 0.55 | 0.25 | 0.10 | 0.10 | 图表交易者 |
| 宏观派 | 0.20 | 0.25 | 0.25 | 0.30 | 重视链上估值 |
| 情绪派 | 0.25 | 0.25 | 0.40 | 0.10 | 情绪博弈 |
| 资金派 | 0.20 | 0.50 | 0.20 | 0.10 | 合约/费率专注 |

---

## 项目文件结构

```
alphasentinel/
├── 📄 docker-compose.yml      # 容器编排
├── 📄 Dockerfile              # 镜像定义
├── 📄 requirements.txt        # Python依赖
├── 📄 .env.example            # 环境变量模板
│
├── config/
│   └── settings.py            # 全局配置（所有可调参数）
│
├── crawler/
│   ├── base.py                # 爬虫基类（重试/熔断/反爬）
│   ├── feixiaohao.py          # 非小号快讯+行情采集
│   └── coinglass.py           # 资金费率/恐惧贪婪/鲸鱼转账
│
├── storage/
│   ├── database.py            # 异步PostgreSQL连接
│   ├── redis_client.py        # Redis缓存（冷却期/计数）
│   └── models.py              # SQLAlchemy ORM模型
│
├── indicators/
│   └── calculator.py          # 四维指标计算引擎
│
├── llm_engine/
│   └── sentiment.py           # LLM分析（四场景+RAG框架）
│
├── signal_engine/
│   └── synthesizer.py         # 信号合成+极值警报监控
│
├── push/
│   └── notifier.py            # 钉钉/微信推送+频率控制
│
├── scheduler/
│   └── main.py                # 任务调度器（核心入口）
│
├── api/
│   └── main.py                # FastAPI Web控制台
│
├── scripts/
│   ├── init_db.sql            # 数据库初始化SQL
│   └── quick_start.sh         # 一键启动脚本
│
└── tests/
    └── test_core.py           # 核心逻辑单元测试
```

---

## 常用运维命令

```bash
# ─── 日志监控 ─────────────────────────────────────────
docker compose logs -f scheduler          # 实时调度器日志
docker compose logs -f api                # API日志
docker compose logs --tail=100 scheduler  # 查看最近100行

# ─── 服务管理 ─────────────────────────────────────────
docker compose restart scheduler          # 重启调度器
docker compose restart api                # 重启API
docker compose down                       # 停止所有服务
docker compose down -v                    # 停止并清空数据（慎用）

# ─── 状态查询 ─────────────────────────────────────────
# 查看今日信号
curl "http://localhost:8000/api/signals?hours=24" | python3 -m json.tool

# 查看BTC最新指标
curl "http://localhost:8000/api/indicators/BTC?hours=1" | python3 -m json.tool

# 查看爬虫状态
curl "http://localhost:8000/api/dashboard" | python3 -m json.tool

# 查看信号胜率（需要先有反馈数据）
curl "http://localhost:8000/api/performance?days=30" | python3 -m json.tool

# ─── 数据库直连（调试用）──────────────────────────────
docker compose exec postgres psql -U alpha -d alphasentinel

# 查看最新快讯
\c alphasentinel
SELECT title, llm_sentiment_short, llm_narrative_tag FROM market_news 
ORDER BY published_at DESC LIMIT 10;

# 查看信号历史
SELECT coin_id, signal_type, level, composite_score, created_at 
FROM signals ORDER BY created_at DESC LIMIT 20;

# ─── 本地测试（无Docker）──────────────────────────────
# 安装依赖
pip install -r requirements.txt

# 运行核心逻辑测试（无需数据库）
cd alphasentinel
python tests/test_core.py
```

---

## 扩展开发

### 接入新数据源

在 `crawler/` 目录新建文件，继承 `BaseCrawler`：

```python
from crawler.base import BaseCrawler

class MyNewCrawler(BaseCrawler):
    source_name = "my_source"
    
    async def fetch(self) -> list[dict]:
        data = await self._fetch("https://api.example.com/data")
        return [self._normalize(item) for item in data.get("items", [])]
```

然后在 `scheduler/main.py` 的 `_register_jobs()` 中注册定时任务即可。

### 自定义复合指标

系统支持Python表达式语法的自定义指标（PRD 5.6 DSL）：

```python
# 示例：超卖反弹信号
# (rsi_14 < 30) AND (funding_rate < -0.005) AND (llm_sentiment_short > 0)

# 在 indicators/calculator.py 的 custom_indicators 字典中添加
CUSTOM_INDICATORS = {
    "oversold_bounce": lambda raw: (
        1.0 if (
            (raw.get("rsi_14", 50) < 30) and
            (raw.get("funding_rate", 0) < -0.005) and
            (raw.get("llm_sentiment_avg", 0) > 0)
        ) else 0.0
    )
}
```

### 修改推送模板

在 `push/notifier.py` 的 `format_signal_message()` 函数中修改消息格式，支持Markdown语法。

---

## 风险提示

> ⚠️ **本系统输出的所有信号、建议、分析均为辅助参考，不构成任何形式的投资建议。**
> 
> 加密货币市场存在极高风险，您的资产可能全部损失。
> 请独立判断，量力而行，自负盈亏。
> 
> **AI是参谋，不是司令。最终决策权永远在你自己手里。**

---

## 版本历史

| 版本 | 日期 | 主要变更 |
|------|------|----------|
| V1.0 | 2026.02 | 初始版本：四维指标+L0-L4推送 |
| V2.0 | 2026.02 | 融合RAG+叙事识别+矛盾检测 |
| **V3.0** | **2026.02** | **完整代码实现：Kafka架构+NVT/MVRV+全套API** |
# alphasentinel
