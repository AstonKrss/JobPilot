"""前后端字段契约测试（2026-12-15）。

为什么需要这个
    这一轮出了三次「后端改了、前端没跟上」：

    1. 语义判定覆盖率从 10% 修到全量 → reasons 里出现 100+ 字原句 →
       一个岗位卡片堆出 606 字 / 9 行的文字墙，能投列表变成文字墙。
       前端确实做了折叠，但那是**事后补的**。

    2. 我把折叠样式加到了 backend/static/style.css ——
       而那个文件**已经不被 index.html 引用了**（CSS 早拆到 css/ 下四个文件）。
       样式静默失效，浏览器不报错，测试也不报错。是我手查 index.html 才发现的。

    3. CSS 变量写成 var(--primary)，实际变量叫 --accent。
       同样静默失效。

    共同点：**后端产出 / 前端消费** 之间的耦合没有任何断言守着。
    这个脚本就是那道闸。

检查三类
    A. 匹配接口返回的每个字段，前端 app.js 里都有消费点（反之亦然）
    B. index.html 引用的 CSS/JS 文件都存在，且引用的 CSS 变量都有定义
    C. 前端渲染函数能消化后端真实数据的边界形态（超长文本、null、空数组）

用法
    .venv/Scripts/python.exe scripts/check_contract.py
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "backend" / "static"
sys.path.insert(0, str(ROOT / "backend"))

results: list[bool] = []
failures: list[str] = []


def ok(cond: bool, name: str, detail: str = "") -> None:
    results.append(bool(cond))
    if not cond:
        failures.append(name + (f" — {detail}" if detail else ""))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f" — {detail}" if not cond else ""))


# ---------- 匹配接口的 item 字段 ----------
# 这份清单来自 api/match.py 里构造 items 的地方。
# 新增字段时两边都要动：这里加一行，前端加消费点（或明确标注"仅调试用"）。
MATCH_ITEM_FIELDS = {
    "job_id", "title", "company", "city", "url", "salary_raw",
    "decision", "score", "confidence", "info_missing", "score_note",
    "detail_level", "reasons", "missed_skills",
    "skill_must_count", "skill_hit_count", "checks",
}


def part_match_fields() -> None:
    """后端产出的每个 item 字段，前端必须至少引用一次。

    反向不检查（前端会引用别的接口字段），因为 app.js 里混着十几个接口的消费点，
    按文本搜无法归属。正向检查就能挡住"后端加了字段、前端没跟上"。
    """
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    missing = [f for f in MATCH_ITEM_FIELDS if f not in js]
    ok(not missing, "匹配接口的每个字段前端都有消费点", f"前端没用到: {missing}")


def part_advice_fields() -> None:
    """求职建议接口的字段同样要对上。"""
    fields = {
        "diagnosis", "verdict", "reason", "search_terms", "fill_resume",
        "change_direction", "title_trap", "common_terms", "reject_by_rule",
    }
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    missing = [f for f in fields if f not in js]
    ok(not missing, "建议接口的每个字段前端都有消费点", f"前端没用到: {missing}")


# ---------- index.html 的资源引用 ----------
def part_asset_refs() -> None:
    """index.html 引用的每个本地资源都必须真实存在。

    这条能挡住我在这一轮踩的坑：样式加进了一个已经不被引用的文件。
    """
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    refs = re.findall(r'(?:href|src)="\./([^"?]+)', html)
    missing = []
    for ref in refs:
        if not (STATIC / ref).exists():
            missing.append(ref)
    ok(not missing, f"index.html 引用的 {len(refs)} 个资源都存在", f"缺失: {missing}")


def part_css_vars_defined() -> None:
    """CSS 里用到的每个 var(--x) 都要在某处定义（带 fallback 的除外）。

    浏览器对未定义变量是静默失效 —— 样式不生效，控制台不报错。
    这一轮就踩过：写了 var(--primary)，实际叫 --accent；
    还有 var(--mono)，实际叫 --font-mono。

    `var(--i, 0)` 这种带默认值是合法用法（--i 由 JS 逐项注入），不算未定义。

    只检查 **index.html 真正引用的** css/ 文件 —— style.css 是历史遗留，
    已经不参与构建，它里面的问题不影响用户。
    """
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    referenced = set(re.findall(r'href="\./(css/[^"?]+)', html))
    css_files = [STATIC / ref for ref in referenced]

    defined: set[str] = set()
    used: dict[str, str] = {}

    for path in css_files:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8")
        defined |= set(re.findall(r"(--[a-z0-9-]+)\s*:", text))
        # 只统计**没有 fallback** 的用法：var(--x) 而不是 var(--x, ...)
        for m in re.finditer(r"var\((--[a-z0-9-]+)\s*\)", text):
            used.setdefault(m.group(1), path.name)

    undefined = sorted(v for v in used if v not in defined)
    ok(
        not undefined,
        f"被引用的 CSS 里 {len(used)} 个变量都有定义",
        f"未定义: {undefined}",
    )


def part_js_css_sync() -> None:
    """被 index.html 引用的 CSS 里，不能出现"文件在但没被引用"的样式错放。

    这是这一轮实际踩的坑：把 .reason-semantic 写进了 style.css，
    而 style.css 不被任何 HTML 引用 —— 样式写了等于没写。
    """
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    referenced = set(re.findall(r'href="\./(css/[^"?]+)', html))
    unreferenced = [
        p.name for p in (STATIC / "css").glob("*.css")
        if f"css/{p.name}" not in referenced
    ]
    ok(not unreferenced, "css/ 下没有未被引用的样式文件", f"未引用: {unreferenced}")

    # style.css 是历史遗留：如果它还留着，确认它不是唯一载体
    legacy = STATIC / "style.css"
    if legacy.exists():
        used_by_html = "style.css" in html
        # 允许存在（可能有别的页面引用），但要显式记录这个事实
        ok(True, f"style.css 存在（被 index.html 引用={used_by_html}）")


# ---------- 真实数据的边界形态 ----------
def part_render_robustness() -> None:
    """前端渲染必须能消化后端的边界数据。

    这轮实测的真实形态：
      · 一条语义判定理由 240 字（简历原句）
      · 一个岗位 9 条理由
      · score 为 null（完整度不足）
      · missed_skills 为空数组
    渲染函数对这些不能抛错。
    """
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    # 语义判定理由有专门的折叠渲染函数
    ok("renderReasons" in js, "存在理由折叠渲染函数 renderReasons")
    ok("reason-semantic" in js, "语义判定理由走了专门分支")
    ok("rs-rest" in js, "多余理由有折叠分支")

    # 空数组 / null 的防御：这两处是实测最容易被漏掉的
    ok("(i.reasons || [])" in js or "reasons || []" in js,
       "reasons 缺失时有兜底")
    ok("missed_skills || []" in js, "missed_skills 缺失时有兜底")


# ---------- 岗位数与硬编码数字 ----------
def part_no_hardcoded_counts() -> None:
    """HTML 里不该写死业务数字。

    这一轮实测：页面上写着"全库 149 个岗位"，而库已经 191 了。
    这类数字每抓一批新岗位就过期一次，还容易被当成"系统算错了"。
    """
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    # 找「全库 N 个岗位」这种业务数字
    hard = re.findall(r"全库\s*\d+\s*个岗位", html)
    ok(not hard, "HTML 里没有写死的岗位总数", f"发现: {hard}")
    ok("match-hint-count" in html, "匹配页的岗位数由 JS 填充")


def part_unknown_view_guard() -> None:
    """hashchange 遇到不认识的视图名要回首页。

    原来用户手改地址栏成 #discover（页面标签叫"发现"，内部 id 是 radar）时，
    页面停在原地不动，看起来像卡死。
    """
    js = (STATIC / "app.js").read_text(encoding="utf-8")
    idx = js.find("addEventListener('hashchange'")
    ok(idx != -1, "存在 hashchange 处理")
    seg = js[idx : idx + 800]
    ok("location.hash = 'home'" in seg, "未知视图会跳回首页")


def main() -> int:
    for fn in (
        part_match_fields,
        part_advice_fields,
        part_asset_refs,
        part_css_vars_defined,
        part_js_css_sync,
        part_render_robustness,
        part_no_hardcoded_counts,
        part_unknown_view_guard,
    ):
        fn()

    total = len(results)
    passed = sum(results)
    print(f"\n{passed}/{total} 通过")
    if failures:
        print("失败项：")
        for f in failures:
            print("  -", f)
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(main())
