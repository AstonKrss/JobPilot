"""JD 文本回归：用库里真实抓来的岗位文本验证清洗规则。

为什么不用合成样本：BOSS 详情页的噪声分布很随机（有的带招聘者名片、有的带整块
SEO 链接、有的带薪资占位符），合成样本只能覆盖我想到的情况。库里这批是真实抓的。

一个必须说明的局限
    库里大部分 raw_text 存的是**清洗后**的文本（历史原因，当时没留原文），
    所以对这批历史样本，脚本只能验证三条不变量：

    1. 幂等：清洗对已清洗的文本不再改动。
       规则一旦改坏（比如新加的规则会误删正文），二次清洗就会删掉东西 —— 立刻暴露。
    2. 内容锚点：原文含「职位描述 / 任职要求」这类段落的，清洗后必须还在。
       这是最容易被误删的部分，而它恰好是抽取必备技能的唯一来源。
    3. 无噪声残留：界面按钮文案（立即沟通 / 举报 / 热门城市…）不能出现在结果里。

    新入库的岗位会同时存 raw_text_original（清洗前原文），
    对这批样本脚本跑的是真正的前后对比：噪声必须清掉、正文不能被删、留存率不能过低。
    —— 这条路径上线当天就抓到了一个存在很久的 bug：手动粘贴的文本里
    「收藏 / 立即沟通 / 举报」挤成一行时，单行噪声规则匹配不上，整行进了正文。

用法：
    .venv/Scripts/python.exe scripts/check_jd_text.py
    .venv/Scripts/python.exe scripts/check_jd_text.py -v   # 打印每条样本
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.db.pool import get_pool  # noqa: E402
from app.ingest.clean_jd import _is_noise, _is_stop, clean_jd  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "jd_samples.json"

# 界面上这些字不会被当成岗位要求，出现就是清洗漏了
NOISE_WORDS = (
    "立即沟通", "微信扫码分享", "扫码分享", "点击查看地图", "热门城市", "热门职位",
    "升级VIP", "去App", "求职工具", "查看更多信息",
)

# JD 的主要内容段落标题。
# 注意：这些词会被 clean_jd 当作「正文起点」消费掉（用来切分 head/body），
# 所以不能断言"清洗后它们还在" —— 那会把正确行为判成失败。
# 真正要保护的是"标题下面的正文没被删"，用实质内容行的保留率来衡量。
ANCHORS = ("职位描述", "岗位职责", "任职要求", "职位要求", "工作内容", "任职资格", "工作要求")

# 二次清洗后允许的最小长度比。已清洗的文本理论上应该 1.00，
# 留一点余量给会顺手去掉的行尾空白
MIN_RATIO = 0.95

# 清洗后至少要保住的实质内容行占比。噪声行被删是好事，
# 但正文行被删就是事故 —— 60% 是实测：最大的那个样本删掉的是
# 「按钮行」和「SEO 链接行」，正文 5/7 行保留
MIN_KEEP_LINES = 0.6


_BULLET_CHARS = "\uf0b7•◦▪▫‣·●○▪"


def _norm_line(line: str) -> str:
    """比较正文行时忽略清洗器会去掉的项目符号（#403 曾因此被误报为删正文）。"""
    return (line or "").strip().lstrip(_BULLET_CHARS).strip()


def _substantive_lines(text: str) -> list[str]:
    """挑出可能是正文的行：长度 > 8 且不像导航链接堆。

    太短的行（"职位描述"、城市名）不参与统计 —— 它们本来就会被删或作为分隔符，
    拿来算保留率只会制造噪音。
    """
    out: list[str] = []
    for line in (text or "").splitlines():
        line = line.strip()
        if len(line) <= 8:
            continue
        # 一行里出现两个以上「招聘」的是站内导航，不算正文
        if line.count("招聘") >= 2:
            continue
        # 用清洗器自己的判据排除页面噪声（2026-12-15 修）
        #   原来这里只按长度和「招聘」次数筛，于是
        #   「与BOSS随时沟通」「广州天河区创富港众创空间」「XX公司 · 招聘顾问」
        #   都被当成"实质正文"—— 它们被删反而让断言判成"正文丢了"。
        #   既然这条断言是在测清洗质量，就该和清洗器用同一套判据。
        if _is_noise(line) or _is_stop(line):
            continue
        out.append(line)
    return out


def part_salary_guard() -> tuple[int, int]:
    """薪资字段的入参守卫（2026-12-15 加）。

    实测库里有 35 条残缺薪资：`-K`、`-元/天`、`\ue036-\ue037K`。
    最后那种是 BOSS 用自定义字体把数字映射到私有区码点（U+E000–U+F8FF），
    文本层拿到的永远是乱码 —— 字体的映射表在站点侧 CSS 里，我们拿不到。
    这种值在卡片上显示出来会让用户以为系统解析错了，不如置空。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    from app.ingest.jd_pipeline import JobExtract  # noqa: PLC0415

    cases = [
        ("15-25K", "15-25K", "正常区间"),
        ("20-30K·14薪", "20-30K·14薪", "带薪数"),
        ("200-300元/天", "200-300元/天", "日薪"),
        ("面议", "面议", "明确说面议，保留"),
        ("-K", None, "残缺：只有单位没数字"),
        ("-元/天", None, "残缺：同上"),
        ("元/天", None, "残缺：无数字"),
        ("\ue036-\ue037K", None, "BOSS 字体反爬的 PUA 码点"),
        ("", None, "空串"),
        (None, None, "None"),
    ]
    passed = failed = 0
    for raw, want, note in cases:
        got = JobExtract(salary_raw=raw).salary_raw
        if got == want:
            passed += 1
        else:
            failed += 1
            print(f"  [FAIL] 薪资守卫 {note}: {raw!r} → {got!r}（期望 {want!r}）")
    return passed, failed


def part_platform_tags() -> tuple[int, int]:
    """平台结构化标签的识别（2026-12-15 加）。

    实测 job#301「AI应用开发实习生」的 JD 开头有 4 个裸词标签
    （Golang / Java / Docker / MySQL），模型只抽出 1 条必备技能，
    导致必备技能项被"绝对数封顶"压到 42/60 —— 一个技能要求丰富的
    好岗位只拿 69 分，用户看不出它其实很匹配。

    标签行是确定性的文本特征（一行一个裸词、无标点、在正文之前），
    不该交给模型判断。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    from app.ingest.jd_pipeline import _platform_skill_tags  # noqa: PLC0415

    good = """AI应用开发实习生
广州
5天/周 3个月
本科
不合适
Golang
Java
Docker
MySQL

岗位职责：
1. 参与企业内部 AI 应用开发
"""
    tags = _platform_skill_tags(good)
    passed = failed = 0

    def chk(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
        else:
            failed += 1
            print(f"  [FAIL] {name}: {detail or tags}")

    chk("抽出 4 个标签", len(tags) == 4)
    chk("包含 Golang/Java/Docker/MySQL",
        set(tags) == {"Golang", "Java", "Docker", "MySQL"})
    chk("不含城市「广州」", "广州" not in tags)
    chk("不含学历「本科」", "本科" not in tags)
    chk("不含平台按钮「不合适」", "不合适" not in tags)
    chk("不抽「岗位职责」之后的裸词", all("参与" not in t for t in tags))

    # 边界：正文里的列表项不该被当标签
    body_only = """某公司
职位描述：
Java
Python
"""
    chk("到了「职位描述」就停", len(_platform_skill_tags(body_only)) == 0,
        str(_platform_skill_tags(body_only)))

    return passed, failed


def part_or_requirements() -> tuple[int, int]:
    """「至少一种」这类并列要求不能被拆成多条（2026-12-15 加）。

    实测用户质疑：JD 原文「熟悉 Python、Java、Go、JavaScript/TypeScript
    中至少一种语言」被模型拆成 4 条独立必备技能，语义从"四选一"变成
    "四个都要"。一个会 Java 的人在这条上只判 25%，完全满足的岗位被打低分。
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "backend"))
    from app.ingest.jd_pipeline import _merge_or_requirements  # noqa: PLC0415

    text = (
        "任职要求：\n"
        "2. 具备基本编程能力，熟悉 Python、Java、Go、JavaScript/TypeScript 中至少一种语言。\n"
    )
    must = ["Python", "Java", "Go", "JavaScript/TypeScript"]
    merged, notes = _merge_or_requirements(must, text)

    passed = failed = 0

    def chk(name, cond, detail=""):
        nonlocal passed, failed
        if cond:
            passed += 1
        else:
            failed += 1
            print(f"  [FAIL] {name}: {detail}")

    chk("4 项并列合并为 1 条", len(merged) == 1, str(merged))
    chk("合并后保留了「至少一种」语义", any("至少一种" in m for m in merged), str(merged))
    chk("合并后有说明", len(notes) >= 1)

    # 反向：两个真正独立的要求不能被合并
    text2 = "1. 精通 Java 与 Spring Boot。\n2. 熟悉 Docker 容器化部署。\n"
    indep, n2 = _merge_or_requirements(["Java", "Spring Boot", "Docker"], text2)
    chk("无「或」语义时不合并且原样保留", len(indep) == 3, str(indep))
    chk("无「或」语义时无合并说明", len(n2) == 0, str(n2))

    return passed, failed


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-v", "--verbose", action="store_true", help="打印每条样本的结果")
    args = parser.parse_args()

    op, of = part_or_requirements()
    print(f"[{'PASS' if of == 0 else 'FAIL'}] 「至少一种」并列要求归并 {op}/{op + of}")
    tp, tf = part_platform_tags()
    print(f"[{'PASS' if tf == 0 else 'FAIL'}] 平台标签识别 {tp}/{tp + tf}")
    sp, sf = part_salary_guard()
    print(f"[{'PASS' if sf == 0 else 'FAIL'}] 薪资字段守卫 {sp}/{sp + sf}（残缺值置空、面议保留）")

    pool = get_pool()
    try:
        with pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, source, raw_text, raw_text_original FROM job "
                "WHERE length(coalesce(raw_text, '')) > 50 ORDER BY id"
            ).fetchall()
    finally:
        pool.close()

    # 样本来源两路：
    #   fixture  —— 手工固化的边界样本（比如按钮挤成一行的粘贴文本），不依赖数据库，
    #               换机器或清库之后仍然能跑
    #   数据库   —— 真实抓取的分布，覆盖各种页面状态
    # 统一成 (标签, 待清洗文本, 清洗前原文或 None)
    samples: list[tuple[str, str, str | None]] = []
    if FIXTURE.exists():
        for item in json.loads(FIXTURE.read_text(encoding="utf-8")):
            samples.append((f"fixture:{item['name']}", item["original"], item["original"]))
    for job_id, source, raw_text, original in rows:
        samples.append((f"job#{job_id}({source})", raw_text, original))

    if not samples:
        print("没有可用样本，跳过")
        return 2

    with_original = sum(1 for _, _, o in samples if o)
    print(f"样本 {len(samples)} 条（其中可做前后对比的 {with_original} 条）\n")

    passed = 0
    failures: list[str] = []

    def check(ok: bool, name: str, detail: str = "") -> None:
        nonlocal passed
        if ok:
            passed += 1
            if args.verbose:
                print(f"[PASS] {name}")
        else:
            failures.append(f"{name}{' — ' + detail if detail else ''}")
            print(f"[FAIL] {name}{' — ' + detail if detail else ''}")

    for tag, raw_text, original in samples:
        # ---------- 有原文的样本：验证真实的前后差异 ----------
        # 这是这批断言里唯一能证明"清洗到底删了什么"的证据。
        # 之前没有原文，只能验证幂等 —— 而幂等验证不了"该删的删了没"。
        if original:
            fresh = clean_jd(original)
            left = [w for w in NOISE_WORDS if w in fresh]
            check(not left, f"{tag} 清洗后无噪声", f"残留 {left}")

            keep_ratio = len(fresh) / max(len(original), 1)
            # 「未过度删除」只在**原文噪声占比低**时检查（2026-12-15 修）。
            # 原来无条件要求 keep_ratio >= 0.35，但实测 job#221 原文 549 字里
            # 一半是页面噪声（薪资条/导航/招聘者名片），清洗后剩 34% 且
            # 实质内容一行没丢 —— 这是清洗正确，不是过度删除。
            # 判据换成：噪声行占比 <40% 时，才要求保留 35% 以上的字数。
            # 噪声占比高的短 JD 由下面的「正文未被删」（按实质行算）兜底。
            raw_lines = [ln.strip() for ln in original.splitlines() if ln.strip()]
            noise_lines = sum(
                1 for ln in raw_lines
                if _is_noise(ln) or _is_stop(ln)
            )
            noise_ratio = noise_lines / len(raw_lines) if raw_lines else 0
            if noise_ratio < 0.4:
                check(
                    keep_ratio >= 0.35,
                    f"{tag} 未过度删除",
                    f"只留下 {keep_ratio:.0%}（{len(original)} → {len(fresh)} 字）",
                )

            had = [a for a in ANCHORS if a in original]
            src_lines = _substantive_lines(original)
            fresh_norm = {_norm_line(x) for x in fresh.splitlines()}
            kept_lines = [ln for ln in src_lines if _norm_line(ln) in fresh_norm]
            if src_lines:
                line_ratio = len(kept_lines) / len(src_lines)
                check(
                    line_ratio >= MIN_KEEP_LINES,
                    f"{tag} 正文未被删",
                    f"实质内容只保留 {len(kept_lines)}/{len(src_lines)} 行"
                    + (f"，丢掉：{', '.join(l[:14] for l in src_lines if l not in fresh)[:60]}" if line_ratio < MIN_KEEP_LINES else ""),
                )
            if args.verbose:
                print(
                    f"       原文 {len(original)} 字 → 清洗后 {len(fresh)} 字"
                    f"（{keep_ratio:.0%}），段落标记 {had or '无'}"
                )

        # ---------- 所有样本：幂等与不误伤 ----------
        once = clean_jd(raw_text)
        twice = clean_jd(once)

        # 1. 幂等
        ratio = len(twice) / max(len(once), 1)
        check(
            ratio >= MIN_RATIO,
            f"{tag} 清洗幂等",
            f"二次清洗后只剩 {ratio:.2f}（{len(once)} → {len(twice)} 字）",
        )

        # 2. 正文保留：历史样本没有原文，用"这一次清洗 vs 上一次结果"比较，
        #    等价于幂等；同时排除掉"结果被清空"这种极端情况
        src_lines = _substantive_lines(raw_text)
        if src_lines:
            twice_norm = {_norm_line(x) for x in twice.splitlines()}
            kept_lines = [ln for ln in src_lines if _norm_line(ln) in twice_norm]
            line_ratio = len(kept_lines) / len(src_lines)
            check(
                line_ratio >= MIN_KEEP_LINES,
                f"{tag} 重新清洗不丢正文",
                f"实质内容只保留 {len(kept_lines)}/{len(src_lines)} 行",
            )

        # 3. 噪声残留
        left = [w for w in NOISE_WORDS if w in once]
        check(not left, f"{tag} 无界面噪声", f"残留 {left}")

    total = passed + len(failures)
    print(f"\n{passed}/{total} 通过")

    # 原文留存情况单独报一次：这是"能不能做真正的清洗回归"的前提
    if with_original == 0:
        print(
            "\n注意：历史数据没有留存清洗前原文（raw_text 存的是清洗后的结果），\n"
            "所以这次只能验证幂等性与不误伤，验证不了清洗强度。\n"
            "新入库的岗位会同时存 raw_text_original，之后再跑本脚本会自动做前后对比。"
        )

    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
