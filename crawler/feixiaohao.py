"""
非小号数据采集模块
包含：快讯采集、行情采集
"""
import hashlib
from datetime import datetime, timezone
from bs4 import BeautifulSoup
from loguru import logger

# 确保这里能正确引用基类
from crawler.base import BaseCrawler


class FeixiaohaoNewsCrawler(BaseCrawler):
    """
    非小号快讯采集器
    """
    source_name = "feixiaohao_news"
    
    # API 配置
    NEWS_API_URL = "https://dncapi.flink1.com/api/v4/news/news?channelid=24&direction=1&per_page=100&isfxh=0&webp=1"
    NEWS_PAGE_URL = "https://www.feixiaohao.com/news/flash.html"

    # 关键词配置
    BULLISH_KEYWORDS = [
        "上涨", "突破", "利好", "增持", "购买", "上市", "通过", "批准",
        "融资", "合作", "创新高", "净流入", "增发", "做多", "看涨",
        "ETF通过", "减半", "流入", "积累", "采用"
    ]
    BEARISH_KEYWORDS = [
        "下跌", "暴跌", "利空", "抛售", "清算", "监管", "禁止", "起诉",
        "黑客", "盗币", "脱锚", "爆仓", "崩盘", "抛压", "流出", "做空",
        "警告", "罚款", "冻结", "停止", "关闭"
    ]

    async def fetch(self) -> list[dict]:
        """采集入口"""
        try:
            return await self._fetch_via_api()
        except Exception as e:
            logger.warning(f"[feixiaohao] API采集失败，降级为页面解析: {e}")
            return await self._fetch_via_page()

    async def _fetch_via_api(self) -> list[dict]:
        """API 采集逻辑"""
        # 必须带的 Headers
        headers = {
            "Accept": "application/json, text/plain, */*",
            "Origin": "https://www.feixiaohao.com",
            "Referer": "https://www.feixiaohao.com/",
        }
        
        # 调用基类 fetch
        data = await self._fetch(self.NEWS_API_URL, headers=headers)
        
        # 结果校验
        if not isinstance(data, dict):
             # 有时候为了调试方便，如果解析失败返回了str，这里做个容错
             if isinstance(data, str):
                 import json
                 try:
                     data = json.loads(data)
                 except:
                     raise ValueError("API返回无法解析的数据")
             else:
                 raise ValueError(f"API返回格式错误: {type(data)}")

        items = data.get("data", {}).get("list", [])
        if not items:
            return []
            
        return [self._normalize_fxh_item(item) for item in items if item]

    def _normalize_fxh_item(self, item: dict) -> dict:
        """数据标准化"""
        title = item.get("title", "") or ""
        content = item.get("content", "") or item.get("share_content", "") or title
        news_id = str(item.get("id", ""))
        
        try:
            ts_val = int(item.get("issuetime", 0))
            if ts_val > 0:
                ts = datetime.fromtimestamp(ts_val, tz=timezone.utc).isoformat()
            else:
                ts = datetime.now(timezone.utc).isoformat()
        except:
            ts = datetime.now(timezone.utc).isoformat()

        # 情感预判
        text = title + str(content)
        sentiment = 0
        if any(k in text for k in self.BULLISH_KEYWORDS): sentiment = 1
        elif any(k in text for k in self.BEARISH_KEYWORDS): sentiment = -1

        return {
            "news_id": news_id,
            "source": item.get("source", "feixiaohao"),
            "title": title.strip(),
            "content": content.strip(),
            "published_at": ts,
            "sentiment_pre": sentiment,
            "tags": self._extract_tags(text),
            "affected_coins": self._extract_coins(text),
            "source_url": item.get("sourceurl", ""),
        }

    async def _fetch_via_page(self) -> list[dict]:
        """页面解析降级逻辑"""
        html = await self._fetch_text(self.NEWS_PAGE_URL)
        soup = BeautifulSoup(html, "lxml")
        results = []
        news_items = soup.select(".flash-list .flash-item, .news-flash-item")

        for item in news_items[:30]:
            try:
                title_el = item.select_one("h3, .title")
                content_el = item.select_one("p, .content")
                if not title_el: continue

                title = title_el.get_text(strip=True)
                content = content_el.get_text(strip=True) if content_el else ""
                
                news_id = hashlib.md5(title.encode()).hexdigest()[:16]
                published_at = datetime.now(timezone.utc).isoformat()
                
                text = title + " " + content
                sentiment = 0
                if any(k in text for k in self.BULLISH_KEYWORDS): sentiment = 1
                elif any(k in text for k in self.BEARISH_KEYWORDS): sentiment = -1

                results.append({
                    "news_id": news_id,
                    "source": self.source_name,
                    "title": title,
                    "content": content,
                    "published_at": published_at,
                    "sentiment_pre": sentiment,
                    "tags": self._extract_tags(text),
                    "affected_coins": self._extract_coins(text),
                    "source_url": "",
                })
            except:
                continue
        return results

    def _extract_tags(self, text: str) -> list[str]:
        tags = []
        kw_map = {
            "ETF": ["ETF", "基金"], "监管": ["监管", "SEC", "起诉"],
            "宏观": ["美联储", "CPI", "加息"], "Meme": ["狗狗", "MEME"]
        }
        for tag, kws in kw_map.items():
            if any(k in text for k in kws): tags.append(tag)
        return tags

    def _extract_coins(self, text: str) -> list[str]:
        coins = []
        coin_map = {"BTC": ["BTC", "比特"], "ETH": ["ETH", "以太"], "SOL": ["SOL"]}
        for c, kws in coin_map.items():
            if any(k in text for k in kws): coins.append(c)
        return coins


class FeixiaohaoPriceCrawler(BaseCrawler):
    """
    非小号(实际走CoinGecko)行情采集
    """
    source_name = "feixiaohao_price"
    COINGECKO_API = "https://api.coingecko.com/api/v3/coins/markets"
    
    COIN_MAP = {
        "bitcoin": "BTC", "ethereum": "ETH", "binancecoin": "BNB",
        "solana": "SOL", "ripple": "XRP", "cardano": "ADA", "dogecoin": "DOGE"
    }

    async def fetch(self) -> list[dict]:
        params = {
            "vs_currency": "usd",
            "ids": ",".join(self.COIN_MAP.keys()),
            "order": "market_cap_desc",
            "per_page": 50,
            "page": 1,
            "sparkline": "false"
        }
        
        try:
            data = await self._fetch(self.COINGECKO_API, params=params)
            
            if not isinstance(data, list):
                logger.warning(f"CoinGecko返回非列表: {type(data)}")
                return []
                
            results = []
            now = datetime.now(timezone.utc).isoformat()
            
            for item in data:
                c_id = self.COIN_MAP.get(item.get("id"), str(item.get("symbol")).upper())
                results.append({
                    "coin_id": c_id,
                    "ts": now,
                    "close": float(item.get("current_price") or 0),
                    "high": float(item.get("high_24h") or 0),
                    "low": float(item.get("low_24h") or 0),
                    "volume": float(item.get("total_volume") or 0),
                    "market_cap": float(item.get("market_cap") or 0),
                    "price_change_24h_pct": item.get("price_change_percentage_24h"),
                    "source": "coingecko"
                })
            return results
        except Exception as e:
            logger.error(f"行情采集失败: {e}")
            return []