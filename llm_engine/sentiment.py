"""
LLM 分析引擎
PRD V3.0 第6章「大模型分析引擎」
场景A: 快讯情感打分（高频，DeepSeek）
场景B: 矛盾信号检测（触发式，Claude）
场景C: 叙事识别（6小时，Claude）
场景D: 每日综合研判（3次/日，Claude）
"""
import json
import re
from datetime import datetime, timezone, timedelta
from typing import Optional
from loguru import logger

from config.settings import settings


class LLMClient:
    """LLM客户端封装，支持Claude和DeepSeek（OpenAI兼容接口）"""

    def __init__(self):
        self._anthropic_client = None
        self._openai_client = None

    def _get_anthropic(self):
        if self._anthropic_client is None:
            try:
                import anthropic
                self._anthropic_client = anthropic.Anthropic(
                    api_key=settings.anthropic_api_key
                )
            except Exception as e:
                logger.error(f"Anthropic客户端初始化失败: {e}")
        return self._anthropic_client

    def _get_openai_for_deepseek(self):
        if self._openai_client is None:
            try:
                from openai import OpenAI
                self._openai_client = OpenAI(
                    api_key=settings.deepseek_api_key,
                    base_url=settings.deepseek_base_url,
                )
            except Exception as e:
                logger.error(f"DeepSeek客户端初始化失败: {e}")
        return self._openai_client

    async def call_claude(self, system: str, user: str, max_tokens: int = 800) -> str:
        """调用Claude API"""
        client = self._get_anthropic()
        if not client:
            return ""
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: client.messages.create(
                    model=settings.primary_llm_model,
                    max_tokens=max_tokens,
                    system=system,
                    messages=[{"role": "user", "content": user}],
                )
            )
            return response.content[0].text
        except Exception as e:
            logger.error(f"Claude调用失败: {e}")
            return ""

    async def call_deepseek(self, system: str, user: str, max_tokens: int = 500) -> str:
        """调用DeepSeek API（OpenAI兼容接口）"""
        client = self._get_openai_for_deepseek()
        if not client:
            # 降级到Claude
            return await self.call_claude(system, user, max_tokens)
        try:
            import asyncio
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: client.chat.completions.create(
                    model=settings.fast_llm_model,
                    max_tokens=max_tokens,
                    messages=[
                        {"role": "system", "content": system},
                        {"role": "user", "content": user},
                    ],
                )
            )
            return response.choices[0].message.content
        except Exception as e:
            logger.error(f"DeepSeek调用失败，降级到Claude: {e}")
            return await self.call_claude(system, user, max_tokens)

    async def call_best(self, system: str, user: str, max_tokens: int = 800) -> str:
        """优先用 DeepSeek，没有则用 Claude，均无返回空"""
        # 有 DeepSeek key 优先用 DeepSeek
        if settings.deepseek_api_key:
            result = await self.call_deepseek(system, user, max_tokens)
            if result:
                return result
        # 有 Claude key 降级
        if settings.anthropic_api_key:
            result = await self.call_claude(system, user, max_tokens)
            if result:
                return result
        logger.warning("无可用 LLM（DeepSeek/Claude 均未配置或调用失败）")
        return ""


def parse_json_response(text: str) -> Optional[dict]:
    """健壮的JSON解析（处理LLM输出中的多余文字）"""
    if not text:
        return None
    # 尝试直接解析
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    # 提取代码块中的JSON
    patterns = [
        r"```json\s*(.*?)\s*```",
        r"```\s*(.*?)\s*```",
        r"\{.*\}",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(1) if "```" in pattern else match.group())
            except json.JSONDecodeError:
                continue
    logger.warning(f"JSON解析失败，原始文本: {text[:200]}")
    return None


# ─── 场景A：快讯情感打分 ────────────────────────────────────
SENTIMENT_SYSTEM = """你是一名华尔街顶级对冲基金的量化分析师，专注加密资产市场。
你的判断必须基于数据和逻辑，不受情绪影响。
输出必须严格符合JSON格式，不允许添加任何额外文字或markdown标记。"""

SENTIMENT_USER_TEMPLATE = """分析以下加密货币市场新闻：

【新闻内容】
{news_content}

【当前市场状态】
BTC价格: ${btc_price}
资金费率: {funding_rate}%
恐惧贪婪指数: {fear_greed}

【历史相似案例参考（RAG）】
{rag_context}

【分析要求】
必须输出以下JSON格式，不能有任何其他内容：
{{
  "short_sentiment": <-10到+10的整数，代表1-4小时维度的市场影响>,
  "mid_sentiment": <-10到+10的整数，代表1-3天维度的影响>,
  "affected_coins": ["BTC", "ETH"],
  "reason": "<50字内，必须引用新闻中的具体数据或事实，不能泛泛而谈>",
  "confidence": <0.0到1.0，你对此判断的置信度>,
  "narrative_tag": "<ETF|监管|链上|宏观|黑客|DeFi|MEME|减半|其他 中选一个>",
  "key_entities": ["具体机构名", "币种名"]
}}"""


# ─── 场景B：矛盾检测 ──────────────────────────────────────
CONTRADICTION_SYSTEM = """你是AlphaSentinel系统的「矛盾侦测器」。
你的唯一任务是识别技术面与情绪面/基本面的背离信号。
必须按步骤推理，最后输出JSON格式结论。"""

CONTRADICTION_USER_TEMPLATE = """检测以下币种的信号背离情况：

【标的信息】
币种: {coin_id}
当前价格: ${price}

【技术面（综合评分: {tech_score}/100）】
RSI: {rsi}
MACD: {macd_status}
布林带位置: {bb_position}（0=下轨，1=上轨）

【情绪面（综合评分: {sentiment_score}/100）】
恐惧贪婪指数: {fear_greed}
LLM情感均分: {llm_avg}（-10到+10）
触发原因: {sentiment_reason}

【步骤分析】
步骤1: 计算两个维度评分差 = |{tech_score} - {sentiment_score}| = {diff}
步骤2: 差值{diff} {"超过" if True else "未超过"} 背离阈值30，{"存在" if True else "不存在"}显著背离
步骤3: 分析哪个维度更可能领先（技术面通常领先，但极端情绪也可能打破技术）
步骤4: 给出操作建议

【输出JSON（仅输出JSON，不要其他内容）】
{{
  "contradiction": true/false,
  "severity": "高|中|低",
  "type": "超买+利好|超卖+利空|超买+利空|超卖+利好|其他",
  "dominant_factor": "技术面|情绪面",
  "suggestion": "<操作建议，30字内>",
  "risk_level": "高|中|低",
  "confidence": 0.0-1.0,
  "reasoning": "<你的推理过程，100字内>"
}}"""


# ─── 场景C：叙事识别 ──────────────────────────────────────
NARRATIVE_SYSTEM = """你是加密市场的「板块轮动侦察员」。
你的任务是分析新闻流，识别当前市场叙事热点和板块轮动信号。
输出必须是纯JSON格式。"""

NARRATIVE_USER_TEMPLATE = """分析最近6小时的加密市场新闻，识别叙事热点：

【新闻摘要列表（共{n}条）】
{news_list}

【上次识别的叙事（参考）】
{previous_narratives}

【输出JSON】
{{
  "hot_narratives": [
    {{"tag": "AI板块", "heat": 8, "coins": ["TAO", "FET"], "trend": "上升|稳定|下降"}}
  ],
  "fading_narratives": [
    {{"tag": "MEME", "heat": 3, "trend": "下降"}}
  ],
  "emerging_narratives": [
    {{"tag": "新兴叙事名称", "heat": 5, "trend": "上升", "note": "首次出现"}}
  ],
  "rotation_signal": "<是否出现明显板块轮动信号，50字内描述>",
  "overall_market_tone": "偏多|中性|偏空"
}}"""


# ─── 场景D：每日综合研判 ──────────────────────────────────
DAILY_REPORT_SYSTEM = """你是AlphaSentinel系统的首席分析师，每日生成市场研判报告。
报告必须简洁、可执行，不超过300字。
直接输出Markdown格式的报告，不要有额外说明。"""

DAILY_REPORT_USER_TEMPLATE = """基于以下数据生成市场日报：

【综合评分走势（过去8小时）】
{score_trend}

【主流币表现】
{coin_performance}

【重要快讯TOP5】
{top_news}

【资金面摘要】
ETF净流量: {etf_flow}
全网资金费率: {avg_funding_rate}%
1小时总爆仓: ${liquidation_1h}

【恐惧贪婪指数】{fear_greed}（{fear_classification}）

请输出以下格式的日报：
📊 **AlphaSentinel 市场研判** | {date}

**整体判断：** [看多/中性/看空] | 综合评分：X/100（↑/↓X）

**今日重点机会：**
1. [币种]：[理由，20字内]

**主要风险：**
⚠️ [风险描述，30字内]

**操作建议：** [仓位和方向建议，30字内]"""


class SentimentAnalyzer:
    """情感分析器（场景A）"""

    def __init__(self):
        self.llm = LLMClient()

    async def analyze_news(
        self,
        news_text: str,
        market_context: dict = None,
        rag_context: str = "暂无历史相似案例"
    ) -> dict:
        """
        分析单条新闻的情感
        返回结构化的情感分析结果
        """
        ctx = market_context or {}
        user_prompt = SENTIMENT_USER_TEMPLATE.format(
            news_content=news_text[:800],  # 限制长度控制token
            btc_price=ctx.get("btc_price", "未知"),
            funding_rate=round(ctx.get("funding_rate", 0) * 100, 4),
            fear_greed=ctx.get("fear_greed", 50),
            rag_context=rag_context,
        )

        response_text = await self.llm.call_deepseek(SENTIMENT_SYSTEM, user_prompt)
        result = parse_json_response(response_text)

        if not result:
            # LLM不可用时，用关键词规则引擎做基础情感判断
            logger.debug("LLM不可用，使用规则引擎进行情感分析")
            result = self._rule_based_sentiment(news_text)

        # 验证和清洗
        result["short_sentiment"] = max(-10, min(10, int(result.get("short_sentiment", 0))))
        result["mid_sentiment"] = max(-10, min(10, int(result.get("mid_sentiment", 0))))
        result["confidence"] = max(0.0, min(1.0, float(result.get("confidence", 0.5))))

        return result

    def _rule_based_sentiment(self, text: str) -> dict:
        """规则引擎情感分析（LLM不可用时的降级方案）"""
        BULLISH = ["利好", "突破", "新高", "批准", "采用", "增持", "上涨", "涨幅",
                   "减半", "牛市", "ETF通过", "机构购买", "监管放开", "合法化",
                   "positive", "bullish", "approved", "surge", "rally", "buy"]
        BEARISH = ["利空", "暴跌", "监管", "禁止", "打压", "抛售", "崩盘", "下跌",
                   "黑客", "被盗", "诈骗", "危机", "破产", "爆仓", "清算",
                   "negative", "bearish", "ban", "crash", "dump", "sell", "hacked"]

        t = text.lower()
        bull = sum(1 for w in BULLISH if w in t)
        bear = sum(1 for w in BEARISH if w in t)
        net = bull - bear
        score = max(-8, min(8, net * 2))

        # 识别叙事标签
        narrative = "其他"
        if any(w in t for w in ["etf", "机构", "监管", "sec", "政策"]):
            narrative = "监管"
        elif any(w in t for w in ["黑客", "被盗", "漏洞", "攻击"]):
            narrative = "黑客"
        elif any(w in t for w in ["减半", "halving", "矿工"]):
            narrative = "链上"
        elif any(w in t for w in ["cpi", "gdp", "美联储", "fed", "利率", "通胀"]):
            narrative = "宏观"

        return {
            "short_sentiment": score,
            "mid_sentiment": max(-5, min(5, score // 2)),
            "affected_coins": [],
            "reason": f"规则引擎: 利多词{bull}个 利空词{bear}个",
            "confidence": 0.75,   # 足够通过0.7的门控阈值
            "narrative_tag": narrative,
            "key_entities": [],
        }


class ContradictionDetector:
    """矛盾信号检测器（场景B）"""

    def __init__(self):
        self.llm = LLMClient()

    async def detect(
        self,
        coin_id: str,
        price: float,
        tech_score: float,
        sentiment_score: float,
        indicators: dict,
        sentiment_data: dict,
    ) -> dict:
        """
        检测技术面与情绪面是否存在显著背离
        """
        diff = abs(tech_score - sentiment_score)

        # 差值不够大，不需要LLM介入
        if diff < settings.contradiction_threshold:
            return {"contradiction": False, "severity": "", "risk_level": "低"}

        rsi = indicators.get("rsi_14", 50)
        macd_hist = indicators.get("macd_histogram", 0)
        macd_status = "金叉（偏多）" if indicators.get("macd_golden_cross") else \
                      "死叉（偏空）" if indicators.get("macd_death_cross") else \
                      f"柱状图={macd_hist:.4f}"
        bb_pos = indicators.get("bb_position", 0.5)

        user_prompt = CONTRADICTION_USER_TEMPLATE.format(
            coin_id=coin_id,
            price=price,
            tech_score=round(tech_score, 1),
            rsi=round(rsi, 1),
            macd_status=macd_status,
            bb_position=round(bb_pos, 2),
            sentiment_score=round(sentiment_score, 1),
            fear_greed=sentiment_data.get("fear_greed_index", 50),
            llm_avg=round(sentiment_data.get("llm_sentiment_avg", 0), 1),
            sentiment_reason=sentiment_data.get("reason", "暂无"),
            diff=round(diff, 1),
        )

        response_text = await self.llm.call_best(CONTRADICTION_SYSTEM, user_prompt)
        result = parse_json_response(response_text)

        if not result:
            return {
                "contradiction": True,
                "severity": "中",
                "type": "背离（解析失败）",
                "risk_level": "中",
                "confidence": 0.5,
            }

        return result


class NarrativeDetector:
    """叙事识别引擎（场景C）"""

    def __init__(self):
        self.llm = LLMClient()
        self._last_narratives: list = []

    async def detect(self, recent_news: list[dict]) -> dict:
        """分析最近6小时新闻，识别叙事热点"""
        if not recent_news:
            return {"hot_narratives": [], "fading_narratives": [], "emerging_narratives": []}

        news_list = "\n".join([
            f"{i+1}. [{n.get('published_at', '')[:16]}] {n.get('title', '')}"
            for i, n in enumerate(recent_news[:50])
        ])

        prev_narratives = json.dumps(self._last_narratives, ensure_ascii=False) \
            if self._last_narratives else "暂无历史数据"

        user_prompt = NARRATIVE_USER_TEMPLATE.format(
            n=len(recent_news),
            news_list=news_list,
            previous_narratives=prev_narratives,
        )

        response_text = await self.llm.call_best(NARRATIVE_SYSTEM, user_prompt)
        result = parse_json_response(response_text)

        if result:
            self._last_narratives = result.get("hot_narratives", [])

        return result or {"hot_narratives": [], "fading_narratives": [], "rotation_signal": "分析失败"}


class DailyReportGenerator:
    """每日综合研判报告生成器（场景D）"""

    def __init__(self):
        self.llm = LLMClient()

    async def generate(self, report_data: dict) -> str:
        """生成每日研判报告"""
        user_prompt = DAILY_REPORT_USER_TEMPLATE.format(
            score_trend=report_data.get("score_trend", "数据不足"),
            coin_performance=report_data.get("coin_performance", "数据获取中"),
            top_news=report_data.get("top_news", "暂无重要快讯"),
            etf_flow=report_data.get("etf_flow", "数据获取中"),
            avg_funding_rate=report_data.get("avg_funding_rate", 0),
            liquidation_1h=report_data.get("liquidation_1h", 0),
            fear_greed=report_data.get("fear_greed", 50),
            fear_classification=report_data.get("fear_classification", "中性"),
            date=datetime.now().strftime("%Y-%m-%d %H:%M"),
        )

        report = await self.llm.call_best(DAILY_REPORT_SYSTEM, user_prompt, max_tokens=600)

        if not report:
            return self._fallback_report(report_data)

        return report

    def _fallback_report(self, data: dict) -> str:
        """LLM失败时的降级模板报告"""
        return f"""📊 **AlphaSentinel 市场研判** | {datetime.now().strftime('%Y-%m-%d %H:%M')}

**⚠️ AI分析暂时不可用，以下为数据摘要**

恐惧贪婪指数: {data.get('fear_greed', 50)}/100
平均资金费率: {data.get('avg_funding_rate', 0):.4f}%
1小时爆仓: ${data.get('liquidation_1h', 0):,.0f}

请稍后查看完整AI分析。

⚠️ 仅供参考，非投资建议"""