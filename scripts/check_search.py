"""搜索层的单元测试（不需要真实 API key）。

为什么可以零成本测
    搜索层里真正容易出错的是两段**纯逻辑**：
      · build_company_queries / build_job_page_queries —— 查询构造
      · extract_company_names —— 从搜索结果标题里抽公司名
      · looks_like_job_page —— URL 判定
    这三段决定了"搜得对不对"，而且不依赖网络。API 调用本身只是
    HTTP POST + 字段映射，出错的概率远低于这三段。

    真调 API 的端到端测试放在 test_search_live.py（需要配 key）。

用法：
    .venv/Scripts/python.exe scripts/check_search.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}{(' — ' + detail) if detail else ''}")


def part_queries() -> None:
    from app.discover.search import build_company_queries, build_job_page_queries

    print("== 查询构造：找公司 ==")
    qs = build_company_queries("深圳", "后端")
    check("生成了查询", len(qs) >= 3, f"{len(qs)} 条")
    check("查询里带城市", all("深圳" in q for q in qs), str(qs))
    check("查询里带方向", all("后端" in q for q in qs), str(qs))
    check(
        "查询里含「招聘」意图",
        any("招聘" in q for q in qs),
        str(qs),
    )
    check("limit 生效", len(build_company_queries("深圳", "后端", limit=2)) == 2)

    print("\n== 查询构造：找招聘页 ==")
    jq = build_job_page_queries("大疆", "深圳")
    check("生成了查询", len(jq) >= 2, f"{len(jq)} 条")
    check("带公司名", all("大疆" in q for q in jq), str(jq))
    check("带城市", all("深圳" in q for q in jq), str(jq))
    check(
        "用的是招聘语境而非公司名裸搜",
        any("招聘" in q or "加入我们" in q for q in jq),
        str(jq),
    )

    print("\n== 查询构造：边界 ==")
    check("空城市返回空", build_company_queries("", "后端") == [])
    check("空公司返回空", build_job_page_queries("") == [])


def part_extract() -> None:
    from app.discover.search import SearchHit, extract_company_names

    def hit(title: str, url: str = "https://example.com/1") -> SearchHit:
        return SearchHit(title=title, url=url, snippet="", source="test")

    print("\n== 公司名抽取：常见标题形态 ==")
    cases = [
        ("大疆创新 - 招聘官网", "大疆创新"),
        ("腾讯招聘 | 加入我们", "腾讯"),
        ("华为技术有限公司 校园招聘", "华为技术有限公司"),
        ("字节跳动2026届校园招聘正式启动", "字节跳动2026届"),  # 允许带届别，后续搜索会修正
        ("Shopee 招聘 - 深圳", "Shopee"),
        ("小米集团 | 人才招聘", "小米集团"),
    ]
    for title, expect in cases:
        names = extract_company_names([hit(title)])
        ok = bool(names) and expect in names[0]
        check(f"「{title}」→ {names[0] if names else '（空）'}", ok, f"期望含「{expect}」")

    print("\n== 公司名抽取：应被过滤的噪音 ==")
    noise_titles = [
        "2026 深圳招聘网站十大排名",
        "深圳有哪些好公司？ - 知乎",
        "后端开发岗位职责与薪资 - 拉勾",
        "大厂面经汇总 - 小红书",
        "深圳互联网公司名单 - 百度百科",
        "Java 工程师怎么样 - 豆瓣",
    ]
    for t in noise_titles:
        names = extract_company_names([hit(t)])
        check(f"过滤「{t[:20]}…」", names == [], f"误抽：{names}")

    print("\n== 公司名抽取：去重 ==")
    dup = [hit("大疆创新 - 招聘"), hit("大疆创新 | 校园招聘"), hit("DJI 大疆 招聘")]
    names = extract_company_names(dup)
    check("同名不重复（大小写不敏感）", len(names) == len({n.lower() for n in names}), str(names))

    print("\n== 公司名抽取：长度兜底 ==")
    check("单字不抽", extract_company_names([hit("A - 招聘")]) == [])
    check("超长不抽", extract_company_names([hit("某某" * 20 + " - 招聘")]) == [])


def part_url() -> None:
    from app.discover.search_discover import looks_like_job_page

    print("\n== 招聘页 URL 判定：应命中 ==")
    yes = [
        "https://careers.tencent.com/",
        "https://app.mokahr.com/apply/ruijie/26518",
        "https://job.bytedance.com/campus",
        "https://www.dji.com/cn/careers",
        "https://hr.huawei.com/",
        "https://campus.alibaba.com/",
        "https://example.com/join-us",
        "https://example.com/recruit/2026",
    ]
    for u in yes:
        check(f"命中 {u[:48]}", looks_like_job_page(u))

    print("\n== 招聘页 URL 判定：不应命中 ==")
    no = [
        "https://baike.baidu.com/item/腾讯",
        "https://www.zhihu.com/question/123",
        "https://www.xiaohongshu.com/explore/abc",
        "https://www.zhipin.com/job_detail/xxx",   # 招聘平台，走专门适配器
        "https://www.liepin.com/zhaopin/",         # 同上
        "https://www.tencent.com/about",           # 公司主页，不是招聘页
        "",                                        # 空
    ]
    for u in no:
        check(f"不命中 {u[:48] or '（空）'}", not looks_like_job_page(u))


def part_degrade() -> None:
    import asyncio

    from app.config import settings
    from app.discover import search as search_mod

    print("\n== 未配置 key 时的降级 ==")
    old = (settings.search_provider, settings.search_api_key)
    try:
        settings.search_provider = "none"
        settings.search_api_key = ""
        check("available() 返回 False", not search_mod.available())
        hits, err = asyncio.run(search_mod.search("测试"))
        check("search() 返回空结果而非抛异常", hits == [])
        check("错误信息说明未配置", err is not None and "未配置" in err, str(err))

        from app.discover.search_discover import discover_companies

        res = asyncio.run(discover_companies(city="深圳", direction="后端"))
        check("discover_companies 优雅降级", res["candidates"] == [])
        check("note 说明跳过原因", "未配置" in (res.get("note") or ""), str(res.get("note")))
    finally:
        settings.search_provider, settings.search_api_key = old


def part_config() -> None:
    from app.config import settings

    print("\n== 配置项 ==")
    check("有 search_provider", hasattr(settings, "search_provider"))
    check("有 search_api_key", hasattr(settings, "search_api_key"))
    check("有 search_timeout_s", hasattr(settings, "search_timeout_s"))
    check(
        "search_max_queries 是正整数",
        isinstance(settings.search_max_queries, int) and settings.search_max_queries > 0,
    )


def main() -> int:
    part_queries()
    part_extract()
    part_url()
    part_degrade()
    part_config()

    total = PASS + FAIL
    print(f"\n{PASS}/{total} 通过")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
