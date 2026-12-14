"""多格式简历的版面还原与分段测试（不调 LLM，零成本）。

为什么必须做（用户实测提出）
    「这个按照章节切 如果遇到其他简历怎么办？？ 你得制作不同简历去测试呀
     我只是用我的 我的是按照章节的呀？？」

    一直用自己的简历测，等于只测了一种排版。真实世界的简历有双栏、
    侧边栏、时间轴、英文、无章节标题、表格、密集小字号……

它测什么
    只看两个环节，因为这两个环节**不需要模型**、且是后面所有环节的前提：
      1. restore_reading_order：文本块顺序对不对（双栏会不会读串）
      2. chunk_blocks：分段有没有把语义单元切碎

    抽取质量要调模型，单独放在 test_resume_extract.py（会产生费用）。

判据
    每份 fixture 都有固定的三个项目和 13 个技能。断言：
      · 三个项目名都出现在某个 chunk 里
      · 每个项目的职责条数 ≥ 2（能被切碎的信号）
      · 关键技能词出现在 chunks 的文本里（顺序错了也会漏）
      · 章节标题被识别（对无标题简历跳过这条）

用法：
    .venv/Scripts/python.exe scripts/test_resume_formats.py
    .venv/Scripts/python.exe scripts/test_resume_formats.py -v   # 打印每个 chunk
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

FIXTURES = ROOT / "data" / "fixtures" / "resumes"

PASS = 0
FAIL = 0
VERBOSE = "-v" in sys.argv

# fixture 里固定出现的三个项目（见 make_resume_fixtures.py）
EXPECT_PROJECTS = ["分布式任务调度平台", "实时日志分析系统", "在线考试系统"]
EXPECT_SKILLS = ["Java", "Spring Boot", "MySQL", "Redis", "Kafka", "ClickHouse", "ZooKeeper"]
# 每个项目的职责关键词（用来判断有没有被切碎）
EXPECT_DUTY_MARKERS = {
    "分布式任务调度平台": ["ZooKeeper", "分片", "重试"],
    "实时日志分析系统": ["Kafka", "ClickHouse", "时间轴"],
    "在线考试系统": ["Redis", "切屏", "读写分离"],
}
# 这份 fixture 没有章节标题，章节断言要跳过
NO_HEADING_FIXTURE = "no_headings"


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name}{(' — ' + detail) if detail else ''}")


def load_chunks(pdf: Path) -> tuple[list, str]:
    from app.ingest.layout import restore_reading_order
    from app.ingest.pdf_text import extract_blocks
    from app.ingest.segment import chunk_blocks

    blocks, kind = extract_blocks(pdf)
    if kind != "text_layer":
        return [], kind
    ordered = restore_reading_order(blocks)
    return chunk_blocks(ordered), kind


def test_one(name: str) -> None:
    pdf = FIXTURES / f"{name}.pdf"
    print(f"\n=== {name} ===")
    if not pdf.exists():
        check(f"{name} 存在", False, "文件不存在，先跑 make_resume_fixtures.py")
        return

    chunks, kind = load_chunks(pdf)
    check("有文本层", kind == "text_layer", f"kind={kind}")
    if not chunks:
        return

    all_text = "\n".join(c.text for c in chunks)
    print(f"  （{len(chunks)} 段，共 {len(all_text)} 字符）")

    if VERBOSE:
        for c in chunks:
            head = c.text.split("\n")[0][:46]
            print(f"    · {len(c.text):>5} | {head}")

    # 1) 三个项目名都在
    missing = [p for p in EXPECT_PROJECTS if p not in all_text]
    check("三个项目名都被读到", not missing, f"缺 {missing}")

    # 2) 每个项目不被切碎：项目名和它的职责关键词要在同一个 chunk 里
    for proj, markers in EXPECT_DUTY_MARKERS.items():
        # 找到含该项目名的 chunk（可能因为分栏被拆到多个，取含名字最多的）
        owners = [c for c in chunks if proj in c.text]
        if not owners:
            check(f"{proj} 找到所属段", False)
            continue
        owner = max(owners, key=lambda c: len(c.text))
        hit = [m for m in markers if m in owner.text]
        check(
            f"{proj} 未被切碎（职责同段）",
            len(hit) >= 2,
            f"同段内只命中 {hit}（需要 ≥2）",
        )

    # 3) 关键技能没丢
    miss_skills = [s for s in EXPECT_SKILLS if s not in all_text]
    check("关键技能都在", not miss_skills, f"缺 {miss_skills}")

    # 4) 章节标题识别（无标题简历跳过）
    if name != NO_HEADING_FIXTURE:
        from app.ingest.segment import _looks_like_section_start

        lines = [ln.strip() for ln in all_text.split("\n") if ln.strip()]
        found = [ln for ln in lines if _looks_like_section_start(ln)]
        check("至少识别出 2 个章节标题", len(found) >= 2, f"只认出 {found[:5]}")

    # 5) 顺序：教育经历应在工作经历之前，工作经历在项目经历之前
    if name not in (NO_HEADING_FIXTURE, "english"):
        def pos(kw: str) -> int:
            return all_text.find(kw)

        edu, exp, proj = pos("教育经历"), pos("工作经历") or pos("实习经历"), pos("项目经历") or pos("项目经验")
        check(
            "章节顺序正确（教育→工作→项目）",
            edu < 0 or exp < 0 or proj < 0 or (edu < exp < proj),
            f"edu={edu} exp={exp} proj={proj}",
        )


def main() -> int:
    if not FIXTURES.exists():
        print(f"fixture 目录不存在：{FIXTURES}")
        print("先运行：.venv/Scripts/python.exe scripts/make_resume_fixtures.py")
        return 1

    pdfs = sorted(FIXTURES.glob("*.pdf"))
    if not pdfs:
        print("没有找到 fixture PDF")
        return 1

    for pdf in pdfs:
        test_one(pdf.stem)

    total = PASS + FAIL
    print(f"\n{'='*60}")
    print(f"{PASS}/{total} 通过")
    if FAIL:
        print("\n失败项说明：")
        print("  「被切碎」= 项目名和职责被分到不同 chunk，抽取时会丢内容")
        print("  「技能缺」= 该词在任一 chunk 里都没出现，通常是分栏读串或落盘丢字")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
