"""网页搜索：可插拔的多 Provider 实现。

为什么需要这一层（用户提出的关键质疑）
    「你说搜索防爬什么的工作量很大？但是为什么 agent 就可以调用 API 去搜索？
      比如你 zcode 那我给这个项目配置这玩意不就可以吗」

    用户是对的。之前我把「搜索」和「抓取网页」混成一件事，说成"工作量很大"。
    实际上这是两件完全不同的事：

        搜索（本模块）      调 API，返回标题+摘要+URL。**不需要处理反爬**，
                           Provider 那边已经把反爬做完了。配个 key 就能用。
        抓取（fetcher.py）  拿到 URL 后去取网页正文。这一步才需要处理
                           WAF、JS 渲染、翻页、限速。

    求职场景里两者的分工：
        搜索 = 「深圳有哪些做 AI 的公司」「XX 公司 招聘 官网」
        抓取 = 拿到官网 URL 后，去抓具体的在招岗位

    之前的 discover 只有抓取没有搜索，所以只能抓已经手工录入的几个来源。
    加上搜索后才能真正"发现"新公司。

Provider 选型
    支持三家，都是「一个 key 一次 HTTP」的形态，不涉及浏览器：
      · Tavily   —— 专为 LLM 应用设计，返回内容已清洗，有 answer 字段
      · Serper   —— Google 结果代理，最全
      · Bocha    —— 中文语境更好（国内站点覆盖优于 Google）

    为什么不直接爬搜索引擎：需要处理验证码、IP 限流、DOM 改版，
    且违反 ToS。API 是唯一正确做法 —— 这正是用户指出的点。

没有配置任何 key 时的行为
    **静默降级为「未启用」，不报错**。搜索是增强能力，不该阻塞主流程。
    调用方通过 `available()` 判断，页面上明确显示"未配置搜索"。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import settings

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class SearchHit:
    """一条搜索结果。字段刻意少 —— 只保留后续步骤真正要用的。"""

    title: str
    url: str
    snippet: str = ""
    # 来源引擎（tavily / serper / bocha），便于排查"为什么这条没搜到"
    source: str = ""

    def to_dict(self) -> dict:
        return {
            "title": self.title,
            "url": self.url,
            "snippet": self.snippet,
            "source": self.source,
        }


def available() -> bool:
    """是否有任何可用的搜索 Provider。"""
    return bool(
        settings.search_api_key
        and settings.search_provider
        and settings.search_provider != "none"
    )


def provider_name() -> str:
    return settings.search_provider if available() else "none"


async def search(query: str, *, limit: int = 8) -> tuple[list[SearchHit], str | None]:
    """执行一次搜索。返回 (结果列表, 错误信息)。

    错误不抛异常而是返回 —— 搜索是增强能力，调用方要能在失败时继续走
    「只用已有来源」的路径，不能让整轮发现挂掉。
    """
    if not available():
        return [], "未配置搜索 API（SEARCH_PROVIDER / SEARCH_API_KEY）"

    provider = settings.search_provider
    try:
        if provider == "tavily":
            return await _search_tavily(query, limit), None
        if provider == "serper":
            return await _search_serper(query, limit), None
        if provider == "bocha":
            return await _search_bocha(query, limit), None
        return [], f"未知的搜索 Provider：{provider}"
    except httpx.TimeoutException:
        return [], "搜索超时"
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code == 401:
            return [], "搜索 API key 无效（401）"
        if code == 429:
            return [], "搜索 API 限流（429），稍后再试"
        return [], f"搜索 API 返回 {code}"
    except Exception as exc:  # noqa: BLE001 - 搜索失败不该中断发现流程
        logger.warning("搜索失败（%s）：%s", provider, exc)
        return [], f"搜索失败：{type(exc).__name__}"


async def _search_tavily(query: str, limit: int) -> list[SearchHit]:
    """Tavily：专为 LLM 应用设计，返回已清洗内容。

    文档：https://docs.tavily.com/documentation/api-reference/endpoint/search
    """
    async with httpx.AsyncClient(timeout=settings.search_timeout_s) as client:
        resp = await client.post(
            "https://api.tavily.com/search",
            json={
                "api_key": settings.search_api_key,
                "query": query,
                "search_depth": "basic",
                "max_results": limit,
                # 不要 Tavily 生成 answer：我们要的是原始结果，不是它的总结
                "include_answer": False,
                "include_raw_content": False,
            },
        )
        resp.raise_for_status()
        data = resp.json()

    return [
        SearchHit(
            title=str(r.get("title") or ""),
            url=str(r.get("url") or ""),
            snippet=str(r.get("content") or "")[:400],
            source="tavily",
        )
        for r in (data.get("results") or [])
        if r.get("url")
    ]


async def _search_serper(query: str, limit: int) -> list[SearchHit]:
    """Serper.dev：Google 结果代理。

    文档：https://serper.dev/playground
    """
    async with httpx.AsyncClient(timeout=settings.search_timeout_s) as client:
        resp = await client.post(
            "https://google.serper.dev/search",
            headers={
                "X-API-KEY": settings.search_api_key,
                "Content-Type": "application/json",
            },
            json={"q": query, "num": limit, "gl": "cn", "hl": "zh-cn"},
        )
        resp.raise_for_status()
        data = resp.json()

    out: list[SearchHit] = []
    # organic 是自然结果；answerBox / knowledgeGraph 偶尔有官网直链
    for r in (data.get("organic") or [])[:limit]:
        if r.get("link"):
            out.append(
                SearchHit(
                    title=str(r.get("title") or ""),
                    url=str(r["link"]),
                    snippet=str(r.get("snippet") or "")[:400],
                    source="serper",
                )
            )
    return out


async def _search_bocha(query: str, limit: int) -> list[SearchHit]:
    """Bocha（博查）：中文语境覆盖优于 Google，适合搜国内公司。

    文档：https://bocha-ai.feishu.cn/wiki/RXEOw02rFiwzGSkd9mUcqoeAnNK
    """
    async with httpx.AsyncClient(timeout=settings.search_timeout_s) as client:
        resp = await client.post(
            "https://api.bochaai.com/v1/web-search",
            headers={
                "Authorization": f"Bearer {settings.search_api_key}",
                "Content-Type": "application/json",
            },
            json={"query": query, "count": limit, "summary": True},
        )
        resp.raise_for_status()
        data = resp.json()

    pages = ((data.get("data") or {}).get("webPages") or {}).get("value") or []
    return [
        SearchHit(
            title=str(p.get("name") or ""),
            url=str(p.get("url") or ""),
            snippet=str(p.get("summary") or p.get("snippet") or "")[:400],
            source="bocha",
        )
        for p in pages[:limit]
        if p.get("url")
    ]


# ---------------------------------------------------------------------------
# 求职场景的查询构造
# ---------------------------------------------------------------------------
# 直接把用户原话丢给搜索引擎效果很差：「帮我找深圳的后端岗位」会搜出
# 一堆招聘平台的聚合页。有效的是「公司名 + 招聘」这类**目标明确**的查询。
#
# 这里把求职意图翻译成几类高命中率的查询模板。


def build_company_queries(city: str, direction: str = "", *, limit: int = 4) -> list[str]:
    """构造「找公司」的查询。

    目标不是直接搜到岗位，而是**发现有哪些公司在招这个方向**。
    搜到公司名之后再走抓取拿具体岗位。
    """
    city = (city or "").strip()
    direction = (direction or "").strip()
    if not city:
        return []

    base = f"{city} {direction}".strip()
    templates = [
        f"{base} 公司 招聘 官网",
        f"{city} {direction} 企业 招人 2026",
        f"{city} {direction} 独角兽 外企 招聘",
        # 最后一条是兜底：方向太窄时（比如"量子计算"）前三条的召回会很差，
        # 退一步搜公司名单反而能捞到一些。**仍然带上方向**，
        # 否则会把城市的全部公司都搜出来，噪声过大。
        f"{city} {direction} 公司 名单" if direction else f"{city} 公司 名单 招聘",
    ]
    return templates[:limit]


def build_job_page_queries(company: str, city: str = "") -> list[str]:
    """构造「找某公司的招聘页」的查询。

    招聘页的典型标题形态：「XX公司招聘」「XX 校园招聘」「XX 加入我们」。
    直接搜「XX 招聘官网」比搜「XX」命中率高一个量级 —— 后者会返回
    公司主页、新闻、百科，还要再判断哪个是招聘入口。
    """
    company = (company or "").strip()
    if not company:
        return []
    suffix = f" {city}".strip() if city else ""
    return [
        f"{company} 招聘 官网{suffix}",
        f"{company} 校园招聘{suffix}",
        f"{company} 加入我们{suffix}",
    ]


def extract_company_names(hits: list[SearchHit]) -> list[str]:
    """从搜索结果里抽公司名。

    刻意**不用模型**：这一步要快、要便宜，而且规则足够。
    标题里常见的形态是「XX公司招聘」「XX科技 - 招聘」「XX | 加入我们」，
    用分隔符和后缀词切片即可。

    质量兜底：抽出来的名字会再走一次搜索验证（找它的招聘页），
    验证失败的自然被过滤掉 —— 所以这里宁可多抽，不要漏。
    """
    import re

    # 标题里这些部分不是公司名
    NOISE_SUFFIX = (
        "招聘", "校园招聘", "社会招聘", "招聘官网", "人才招聘", "加入我们",
        "官方网站", "官网", "首页", "有限公司招聘", "招聘信息", "招贤纳士",
    )
    # 明显的非公司标题（聚合页、问答、百科）
    SKIP_MARKERS = (
        "招聘网站", "招聘平台", "十大", "排名", "哪个好", "怎么样",
        "百度百科", "知乎", "小红书", "豆瓣", "贴吧", "问答",
        "岗位职责", "薪资", "面经", "笔试",
    )

    names: list[str] = []
    seen: set[str] = set()

    for hit in hits:
        title = (hit.title or "").strip()
        if not title:
            continue
        if any(m in title for m in SKIP_MARKERS):
            continue

        # 按常见分隔符切第一段：「XX - 招聘」「XX｜加入我们」
        head = re.split(r"[|\-–—_·:：]", title, maxsplit=1)[0].strip()
        # 去掉招聘类后缀
        for suf in NOISE_SUFFIX:
            if head.endswith(suf):
                head = head[: -len(suf)].strip()
        # 长度兜底：公司名通常 2-20 字
        if not (2 <= len(head) <= 20):
            continue
        # 不能是纯英文短词或纯数字
        if re.fullmatch(r"[A-Za-z0-9\s.]+", head) and len(head) < 4:
            continue
        key = head.lower()
        if key in seen:
            continue
        seen.add(key)
        names.append(head)

    return names
