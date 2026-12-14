"""把「搜索」接入发现流程：搜公司 → 找招聘页 → 抓岗位。

为什么不做成「往 discover_source 表里插一堆来源」
    用户手工维护的来源清单是他信任的少数几个站点（Moka 官方渠道等），
    自动搜索出来的公司每次都不一样，混进去会把这个清单变成垃圾场。
    所以搜索结果**只在当轮有效**：搜到 → 抓 → 入库岗位 → 公司名不落来源表。

三步流水
    1. build_company_queries → 搜「深圳 AI 公司 招聘」拿到一批公司
    2. extract_company_names → 从标题里抽公司名（规则，不调模型）
    3. 对每家公司搜「XX 招聘 官网」→ 取第一个像招聘页的 URL → 抓取

第 3 步的 URL 判定是纯启发式的，宁可漏也不要乱抓：
    抓错页面（比如抓到公司新闻页）只会浪费一次预算并产生一条失败记录，
    但如果把新闻页当成招聘页解析，可能会把「公司简介」当成岗位入库 ——
    那是有害的。
"""

from __future__ import annotations

import logging
from urllib.parse import urlsplit

from ..config import settings
from . import search as search_mod
from .search import SearchHit

logger = logging.getLogger(__name__)

# 招聘页 URL 的常见特征。命中之一即可作为候选
_JOB_PAGE_HINTS = (
    "/careers", "/career", "/jobs", "/job", "/join", "/recruit", "/hr",
    "zhaopin", "/campus", "talent", "hire", "hotjob",
    # ATS 平台的路径特征（Moka / 北森）
    "/apply/", "mokahr", "beisen",
)

# 子域名里出现这些词，说明是招聘专用站（hr.huawei.com / campus.alibaba.com）
_JOB_SUBDOMAIN_HINTS = ("career", "job", "recruit", "hire", "talent", "campus", "hr", "zhaopin")

# 明显不是招聘页的
_NOT_JOB_PAGE = (
    "baike.baidu.com", "zhihu.com", "xiaohongshu.com", "douban.com",
    "tieba.baidu.com", "weibo.com", "bilibili.com", "csdn.net",
    "wikipedia.org", "so.com", "sogou.com", "bing.com",
    # 招聘平台自己：我们已经有专门适配器了，不该走通用抓取
    "zhipin.com", "liepin.com", "zhaopin.com", "51job.com", "lagou.com",
)


def looks_like_job_page(url: str) -> bool:
    """URL 是否像招聘页。

    只看 URL 不看内容：内容是抓回来之后才知道的。
    代价是可能漏掉用「/about/join-us-2024」这类非常规路径的站点，
    但漏掉的代价（少抓一家）远小于抓错的代价（把非招聘内容入库）。
    """
    if not url:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    host = (parts.hostname or "").lower()
    path = (parts.path or "").lower() + "?" + (parts.query or "").lower()

    if any(bad in host for bad in _NOT_JOB_PAGE):
        return False

    # 子域名里带招聘含义（careers.xx.com / hr.huawei.com / campus.alibaba.com）。
    # 只看**子域名部分**而不是整个 host：否则 "hr" 会命中 "chrome" 这类词。
    labels = host.split(".")
    sub = labels[0] if len(labels) > 1 else ""
    if any(h in sub for h in _JOB_SUBDOMAIN_HINTS):
        return True

    return any(h in path for h in _JOB_PAGE_HINTS)


async def discover_companies(
    *,
    city: str,
    direction: str = "",
    max_companies: int = 5,
    notify=None,
) -> dict:
    """搜公司 → 找招聘页。返回 {candidates: [{company, url}], note, failures}。

    只做"找到抓取目标"这件事，不负责抓取 —— 抓取由调用方用 Fetcher 做，
    因为预算要在整个发现轮次里统一核算。
    """
    if not search_mod.available():
        return {
            "candidates": [],
            "note": "未配置搜索 API，跳过搜索发现",
            "failures": [],
        }

    failures: list[dict] = []
    candidates: list[dict] = []
    seen_companies: set[str] = set()

    # ---- 第 1 步：搜「城市 + 方向 + 公司」 ----
    queries = search_mod.build_company_queries(
        city, direction, limit=settings.search_max_queries
    )
    all_hits: list[SearchHit] = []
    for q in queries:
        if notify is not None:
            await notify(f"搜索：{q}")
        hits, err = await search_mod.search(q, limit=8)
        if err:
            failures.append({"source": "搜索", "reason": f"{q} → {err}"})
            continue
        all_hits.extend(hits)

    if not all_hits:
        return {
            "candidates": [],
            "note": f"搜了 {len(queries)} 条查询，没有拿到结果",
            "failures": failures,
        }

    # ---- 第 2 步：抽公司名 ----
    names = search_mod.extract_company_names(all_hits)
    if not names:
        return {
            "candidates": [],
            "note": f"从 {len(all_hits)} 条结果里没抽出像公司名的条目",
            "failures": failures,
        }

    # 直接搜到招聘页的：不用再搜公司
    direct: list[dict] = []
    for hit in all_hits:
        if looks_like_job_page(hit.url):
            company = hit.title.split("-")[0].split("|")[0].strip() or ""
            if company and company.lower() not in seen_companies:
                seen_companies.add(company.lower())
                direct.append({"company": company, "url": hit.url, "via": "直接命中"})

    candidates.extend(direct[: max_companies])

    # ---- 第 3 步：对剩下的公司搜招聘页 ----
    for name in names:
        if len(candidates) >= max_companies:
            break
        if name.lower() in seen_companies:
            continue
        seen_companies.add(name.lower())

        found_url = ""
        for q in search_mod.build_job_page_queries(name, city):
            hits, err = await search_mod.search(q, limit=5)
            if err:
                failures.append({"source": f"搜索 {name}", "reason": err})
                continue
            for hit in hits:
                if looks_like_job_page(hit.url):
                    found_url = hit.url
                    break
            if found_url:
                break

        if found_url:
            candidates.append({"company": name, "url": found_url, "via": "搜索招聘页"})
        else:
            failures.append(
                {"source": name, "reason": "没找到招聘页（可能没有独立招聘站点）"}
            )

    return {
        "candidates": candidates,
        "note": f"从 {len(all_hits)} 条搜索结果里定位到 {len(candidates)} 个招聘页",
        "failures": failures,
    }
