"""多格式简历的**真实抽取**测试（调 LLM，会产生费用）。

与 test_resume_formats.py 的分工
    那个测版面还原 + 分段（零成本、毫秒级），跑得起来说明"切得对"。
    这个测**端到端抽取**：真的调模型，验证不同排版下抽出来的字段
    是否一致。因为切得对不等于抽得对 —— 模型看到双栏文本时的表现
    是另一回事。

成本
    10 份 × 约 5-10 次调用 ≈ ¥0.2-0.3。可以加 --only 只跑某几份。

断言什么
    三个项目都必须抽到（名称匹配宽松），每个项目的职责 ≥ 2 条，
    技能数 ≥ 8，学历/学校/毕业年份三项基本信息正确。
    这些都是"抽不到就是有 bug"的硬指标。

用法：
    .venv/Scripts/python.exe scripts/test_resume_extract.py
    .venv/Scripts/python.exe scripts/test_resume_extract.py --only standard,two_column
    .venv/Scripts/python.exe scripts/test_resume_extract.py -v
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

FIXTURES = ROOT / "data" / "fixtures" / "resumes"

PASS = 0
FAIL = 0
VERBOSE = "-v" in sys.argv

EXPECT_PROJECTS = ["分布式任务调度平台", "实时日志分析系统", "在线考试系统"]
EXPECT = {
    "edu_level": "本科",
    "school": "华南理工大学",
    "graduation_year": 2026,
}
MIN_SKILLS = 8
MIN_DUTIES = 2

# 无标题排版对分段的依赖最强，单独标注（失败时更容易定位）
HARD_FIXTURES = {"no_headings", "dense", "two_column", "sidebar"}


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}{(' — ' + detail) if detail else ''}")


async def extract_one(pdf: Path) -> dict:
    """跑真实的提取 → 脱敏 → 分段 → 抽取链路。"""
    from app.ingest.layout import restore_reading_order
    from app.ingest.pdf_text import extract_blocks
    from app.ingest.extract import extract_profile
    from app.ingest.segment import chunk_blocks
    from app.llm.sanitize import sanitize

    blocks, kind = extract_blocks(pdf)
    if kind != "text_layer":
        return {"_error": f"kind={kind}"}
    ordered = restore_reading_order(blocks)
    for i, b in enumerate(ordered):
        cleaned, _ = sanitize(b.text, detect_name=(i == 0))
        b.text = cleaned
    chunks = chunk_blocks(ordered)
    if not chunks:
        return {"_error": "no chunks"}
    profile, meta = await extract_profile(chunks)
    profile["_meta"] = {
        "chunks": len(chunks),
        "calls": meta.get("calls"),
        "cost": meta.get("cost_cny"),
    }
    return profile


def match_project_name(name: str, expected: str) -> bool:
    """宽松匹配：模型可能加角色后缀或改标点。"""
    a = (name or "").replace(" ", "").replace("｜", "")
    b = expected.replace(" ", "")
    return b in a or a in b


def names_match(a: str, b: str) -> bool:
    """学校/学历这类短词：双向包含即视为匹配。"""
    return (a or "").strip() in (b or "").strip() or (b or "").strip() in (a or "").strip()


async def test_one(name: str) -> None:
    pdf = FIXTURES / f"{name}.pdf"
    print(f"\n=== {name} ===")
    if not pdf.exists():
        check(f"{name} fixture 存在", False)
        return

    try:
        prof = await extract_one(pdf)
    except Exception as exc:  # noqa: BLE001
        check(f"{name} 抽取成功", False, f"{type(exc).__name__}: {exc}")
        return
    if "_error" in prof:
        check(f"{name} 抽取成功", False, prof["_error"])
        return

    meta = prof.get("_meta") or {}
    print(f"  （{meta.get('chunks')} 段，{meta.get('calls')} 次调用，"
          f"¥{meta.get('cost', 0):.4f}）")

    basic = prof.get("basic") or {}
    projects = prof.get("projects") or []
    skills = prof.get("skills") or []

    if VERBOSE:
        print(f"  basic: {basic}")
        print(f"  projects: {[(p.get('name'), len(p.get('highlights') or [])) for p in projects]}")
        print(f"  skills({len(skills)}): {[s.get('name') if isinstance(s, dict) else s for s in skills][:20]}")

    # 1) 三个项目都在
    found = 0
    for exp in EXPECT_PROJECTS:
        if any(match_project_name(p.get("name") or "", exp) for p in projects):
            found += 1
    check(f"三个项目全抽到（{found}/3）", found == 3,
          f"实际项目: {[p.get('name') for p in projects]}")

    # 2) 每个抽到的项目职责 ≥ 2
    thin = []
    for exp in EXPECT_PROJECTS:
        hit = [p for p in projects if match_project_name(p.get("name") or "", exp)]
        if not hit:
            continue
        n = max(len(p.get("highlights") or []) for p in hit)
        if n < MIN_DUTIES:
            thin.append(f"{exp}:{n}条")
    check("每个项目职责 ≥ 2 条", not thin, f"过少: {thin}")

    # 3) 技能数
    check(f"技能 ≥ {MIN_SKILLS} 个", len(skills) >= MIN_SKILLS, f"只有 {len(skills)} 个")

    # 4) 基本信息
    #    英文简历抽出来是英文校名/公司名 —— 那是**正确**的（原文就是英文，
    #    模型忠实抽取）。所以学校/公司用「中英双语候选集」匹配，
    #    而不是只认中文。2026-12-14 第一次跑时这两条假红。
    check("学历=本科", names_match(basic.get("edu_level") or "", EXPECT["edu_level"]),
          f"实际 {basic.get('edu_level')}")
    school = (basic.get("school") or "")
    check(
        "学校正确（中/英任一）",
        any(k in school for k in ("华南理工大学", "South China University")),
        f"实际 {school}",
    )
    gy = basic.get("graduation_year")
    check("毕业年份=2026", str(gy) == str(EXPECT["graduation_year"]), f"实际 {gy}")

    # 5) 工作经历抽到
    exps = prof.get("experiences") or []
    check("抽到 1 段工作经历", len(exps) >= 1, f"只有 {len(exps)} 段")
    if exps:
        e = exps[0]
        company = (e.get("company") or "")
        check(
            "公司名正确（中/英任一）",
            any(k in company for k in ("云启", "Yunqi")),
            f"实际 {company}",
        )
        check("经历职责 ≥ 2 条", len(e.get("highlights") or []) >= 2,
              f"只有 {len(e.get('highlights') or [])} 条")


async def main() -> int:
    only = None
    for i, arg in enumerate(sys.argv):
        if arg == "--only" and i + 1 < len(sys.argv):
            only = set(sys.argv[i + 1].split(","))

    pdfs = sorted(FIXTURES.glob("*.pdf"))
    if only:
        pdfs = [p for p in pdfs if p.stem in only]
    if not pdfs:
        print("没有可测的 fixture")
        return 1

    print(f"将测试 {len(pdfs)} 份简历（每份约 ¥0.02-0.03）")
    for pdf in pdfs:
        await test_one(pdf.stem)

    total = PASS + FAIL
    print(f"\n{'='*60}")
    print(f"{PASS}/{total} 通过")
    if FAIL:
        print("\n失败项排查方向：")
        print("  · 项目名不全 → 分栏读串或分段切碎了项目（先跑 test_resume_formats.py）")
        print("  · 职责过少 → 单次输出被前一个项目吃掉，或分段过大")
        print("  · 技能过少 → 技能章节没被识别成独立段")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
