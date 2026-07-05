"""
爬虫基类
包含：重试逻辑、熔断降级、状态上报、反爬策略、统一入口(run)
"""
import asyncio
import random
import gzip
import json
from abc import ABC, abstractmethod
from datetime import datetime
from typing import Optional, Any, List
import httpx
from loguru import logger
import chardet

# 随机 User-Agent 池
USER_AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:123.0) Gecko/20100101 Firefox/123.0",
]

class BaseCrawler(ABC):
    """爬虫基类 - 所有数据源爬虫继承此类"""

    source_name: str = "base"
    retry_attempts: int = 3
    request_timeout: float = 15.0

    def __init__(self):
        self._consecutive_errors = 0
        self._last_success: Optional[datetime] = None
        self._client: Optional[httpx.AsyncClient] = None

    async def __aenter__(self):
        """进入上下文：初始化 HTTP 客户端"""
        self._client = httpx.AsyncClient(
            timeout=self.request_timeout,
            follow_redirects=True,
            headers=self._get_headers(),
            http2=True,
            verify=False
        )
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        """退出上下文：关闭连接"""
        if self._client:
            await self._client.aclose()

    def _get_headers(self) -> dict:
        """基础请求头"""
        return {
            "User-Agent": random.choice(USER_AGENTS),
            "Accept": "application/json, text/plain, */*",
            # 关键修改：去掉了 'br'，防止服务器返回 Brotli 压缩数据导致无法解码
            "Accept-Encoding": "gzip, deflate", 
            "Connection": "keep-alive",
        }

    async def _random_delay(self, min_s: float = 0.5, max_s: float = 2.0):
        """随机延迟"""
        delay = random.uniform(min_s, max_s)
        await asyncio.sleep(delay)

    def _detect_encoding(self, content: bytes) -> str:
        """自动检测编码"""
        try:
            result = chardet.detect(content)
            encoding = result.get("encoding")
            if not encoding or result.get("confidence", 0) < 0.5:
                return "utf-8"
            if encoding.upper() == "GB2312": return "GBK"
            return encoding
        except Exception:
            return "utf-8"

    async def _fetch(self, url: str, params: dict = None, headers: dict = None) -> Any:
        """执行HTTP请求，含 Gzip 解压逻辑"""
        if not self._client:
            raise RuntimeError("请在 async with 上下文中使用爬虫")

        req_headers = self._get_headers()
        if headers:
            req_headers.update(headers)

        for attempt in range(self.retry_attempts):
            try:
                await self._random_delay()
                response = await self._client.get(url, params=params, headers=req_headers)
                response.raise_for_status()
                
                self._consecutive_errors = 0
                self._last_success = datetime.now()
                
                content = response.content
                
                # Gzip 解压 (只处理gzip，因为header里只请求了gzip/deflate)
                if content.startswith(b'\x1f\x8b'):
                    try:
                        content = gzip.decompress(content)
                    except Exception as e:
                        logger.warning(f"[{self.source_name}] Gzip 解压失败: {e}")

                # JSON 解析 (增强容错)
                try:
                    return json.loads(content)
                except Exception:
                    # 第一次解析失败，尝试 fallback
                    pass
                
                # Fallback 1: 使用 httpx 自带解析
                try:
                    return response.json()
                except Exception:
                    pass
                
                # Fallback 2: 强制解码后再解析
                try:
                    # 使用 errors='ignore' 忽略无法解码的字节（如 0xab），避免程序崩溃
                    encoding = self._detect_encoding(content)
                    text_content = content.decode(encoding, errors="ignore")
                    # 有些API可能会返回 JSONP 或不规范 JSON，这里尝试清理
                    if text_content.strip():
                        return json.loads(text_content)
                except Exception as e:
                    logger.warning(f"[{self.source_name}] JSON解析最终失败: {e}")
                    # 如果实在解析不了，打印前100个字节看看是什么
                    logger.debug(f"[{self.source_name}] 原始数据预览: {content[:100]}")
                    raise ValueError("无法解析响应内容为JSON")

            except httpx.HTTPStatusError as e:
                logger.warning(f"[{self.source_name}] HTTP {e.response.status_code}: {url}")
                if e.response.status_code in (403, 429):
                    await asyncio.sleep(random.uniform(3, 8))
            except Exception as e:
                logger.warning(f"[{self.source_name}] 请求异常: {e}, 重试 {attempt+1}")
                await asyncio.sleep(1.5 ** attempt)

        self._consecutive_errors += 1
        raise Exception(f"[{self.source_name}] 重试耗尽")

    async def _fetch_text(self, url: str, headers: dict = None) -> str:
        """获取HTML文本"""
        if not self._client:
            raise RuntimeError("请在 async with 上下文中使用爬虫")

        req_headers = self._get_headers()
        if headers:
            req_headers.update(headers)

        for attempt in range(self.retry_attempts):
            try:
                await self._random_delay()
                response = await self._client.get(url, headers=req_headers)
                response.raise_for_status()
                self._consecutive_errors = 0
                return response.text
            except Exception as e:
                logger.warning(f"[{self.source_name}] 文本请求失败: {e}")
                await asyncio.sleep(1)
        
        raise Exception("文本请求失败")

    @property
    def is_healthy(self) -> bool:
        return self._consecutive_errors < 5

    @abstractmethod
    async def fetch(self) -> List[dict]:
        """子类必须实现"""
        pass

    async def run(self) -> List[dict]:
        """
        运行采集的统一入口
        """
        if not self.is_healthy:
            logger.error(f"[{self.source_name}] 熔断中，跳过")
            return []

        try:
            async with self:
                data = await self.fetch()
                if data:
                    logger.info(f"[{self.source_name}] 采集成功: {len(data)} 条")
                else:
                    logger.info(f"[{self.source_name}] 采集完成，无数据")
                return data
        except Exception as e:
            logger.error(f"[{self.source_name}] 运行异常: {e}")
            self._consecutive_errors += 1
            return []