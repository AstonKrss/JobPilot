"""语义判定覆盖率与匹配口径回归（2026-12-15 端到端实测暴露的四个问题）。

为什么要有这个脚本
    用户原话：
        「我需要真正agent帮忙提高效率的 不是什么全是算法正则匹配
          请问我做web开发学那么多 我不会web测试？ 正常来说肯定多多少少会一些吧
          我学开发 去做测开 测试绰绰有余吧？ 你不能只靠算法啊」

    他是对的，而实测发现了一个更糟的事实：**语义层写着"逐对裁定"，
    实际只覆盖了 10% 的候选**。用户看到的「够不着的」列表里 9 项有 8 项
    从来没送进模型。这一层的存在意义就是补规则的漏判，结果它自己又制造了
    新的漏判 —— 这种"看起来做了、实际没生效"的缺陷，只有覆盖率断言能守住。

覆盖的四件事
    1. 候选池只含「非技能硬约束已通过」的岗位（已出局的岗位不该占判定预算）
    2. 判定单元是唯一技能，不是「技能 × 岗位」组合（后者会被截断吃掉 90%）
    3. 判为具备的技能必须回填到所有要求它的岗位
    4. 具体技术栈缺失不能被能力类语义命中凑数
    5. 岗位标题点名的核心能力缺失要否决
    6. C++ / C++17 这类版本号差异算同一技术
    7. 资格门槛（C9/QS100/专业限制）不能当技能

用法：
    .venv/Scripts/python.exe scripts/check_semantic.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

results: list[bool] = []
failures: list[str] = []


def ok(cond: bool, name: str, detail: str = "") -> None:
    results.append(bool(cond))
    if not cond:
        failures.append(name + (f" — {detail}" if detail else ""))
    print(f"{'PASS' if cond else 'FAIL'}  {name}" + (f" — {detail}" if not cond else ""))


# ---------- 1 版本号差异算同一技术 ----------
def part_version_suffix() -> None:
    from app.match.skills import resume_token_set, skill_hit

    tokens = resume_token_set([{"name": "C++17"}, {"name": "Python3"}, {"name": "Java"}])

    ok(skill_hit(tokens, "C++"), "「C++」命中简历的「C++17」（版本号差异）")
    ok(skill_hit(tokens, "Python"), "「Python」命中「Python3」")
    ok(not skill_hit(tokens, "JavaScript"), "「JavaScript」不命中「Java」（仍须区分）")
    ok(not skill_hit(tokens, "C"), "「C」不命中「C++17」（++ 不是版本号）")
    ok(not skill_hit(tokens, "C++11"), "「C++11」不命中「C++17」（不同版本，不能反推）")


# ---------- 2 具体技术栈 vs 能力描述 ----------
def part_concrete_tech() -> None:
    from app.match.rules import _is_concrete_tech

    tech = ["PyTorch", "LangChain", "LangGraph", "Hugging Face Transformers",
            "Spark", "Hadoop", "Hive", "Dify", "Spring Boot", "MyBatis", "C++", "SQL"]
    for s in tech:
        ok(_is_concrete_tech(s), f"「{s}」判为具体技术栈")

    ability = ["数据分析", "数据挖掘", "团队协作", "自动化测试经验",
               "具备良好的编码习惯，能够独立完成模块开发",
               "熟悉 Python、Java、Go、JavaScript/TypeScript 中至少一种语言",
               "至少熟悉一种主流前端框架（React / Vue / Angular）",
               "熟练python作为开发语言"]
    for s in ability:
        ok(not _is_concrete_tech(s), f"「{s[:20]}」判为能力描述（不算硬技术栈）")


# ---------- 3 标题核心能力缺失要否决 ----------
def part_title_core() -> None:
    from app.match.rules import _title_core_missing

    cases = [
        ({"title": "数据挖掘工程师"}, ["数据分析", "数据挖掘"], "数据挖掘", "应拦"),
        ({"title": "软件测试实习生"}, ["功能测试", "性能测试"], "功能测试", "应拦"),
        ({"title": "Java开发工程师"}, ["Java", "Spring"], "Java", "应拦"),
        ({"title": "JavaScript开发"}, ["Java"], None, "不该拦（Java≠JavaScript）"),
        ({"title": "Devops实习生"}, ["具备良好的编码习惯"], None, "不该拦"),
        ({"title": "27届管培生"}, ["非纯文科专业"], None, "不该拦"),
        ({"title": "全栈开发工程师"}, ["数据结构与算法"], None, "不该拦（全栈无客观定义）"),
    ]
    for job, miss, want, note in cases:
        got = _title_core_missing(job, miss)
        ok(got == want, f"{job['title']} → {want or '不拦'}", f"得到 {got!r}（{note}）")


# ---------- 4 资格门槛不能当技能 ----------
def part_credential_filter() -> None:
    from app.ingest.jd_pipeline import _looks_like_credential

    creds = ["本科:国内C9，海外QS前100，US50", "非纯文科专业",
             "统招本科及以上学历", "985/211院校毕业", "专业：计算机相关"]
    for s in creds:
        ok(_looks_like_credential(s), f"资格门槛被识别：{s[:24]}")

    skills = ["Java", "Python", "Spring Boot", "Docker/K8s", "自动化测试经验",
              "具备良好的编码习惯，能够独立完成模块开发", "C++", "SQL"]
    for s in skills:
        ok(not _looks_like_credential(s), f"真实技能不被误删：{s[:24]}")


# ---------- 5 语义候选池：只含有机会的岗位 ----------
def part_candidate_pool() -> None:
    """候选池必须排除「非技能硬约束已否决」的岗位。

    实测数据：191 个岗位里 129 个被学历/城市/年限/性质否决。
    它们不进候选池 —— 技能判得再准也改变不了结论。
    """
    from app.match.semantic_judge import _viable_jobs

    profile = {
        "basic": {"edu_level": "本科", "current_city": "深圳", "work_years": 0},
        "skills": [{"name": "Java"}],
        "experience": [],
        "projects": [],
    }
    jobs = [
        # 学历不符 → 该死
        {"job_id": 1, "title": "Java开发", "edu_level": "硕士", "city": "深圳",
         "job_nature": "实习", "must_have_skills": ["Java"]},
        # 城市不符 → 该死
        {"job_id": 2, "title": "Java开发", "edu_level": "本科", "city": "北京",
         "job_nature": "实习", "must_have_skills": ["Java"]},
        # 都符合 → 该活（即使技能未命中，那是语义层要改写的）
        {"job_id": 3, "title": "Java开发", "edu_level": "本科", "city": "深圳",
         "job_nature": "实习", "must_have_skills": ["Java", "Kafka"]},
    ]
    prefs = {"accept_relocation": False, "accept_outsourcing": True,
             "accept_internship": True, "accept_parttime": False,
             "target_cities": ["深圳"]}
    alive = _viable_jobs(profile, jobs, prefs)
    ids = {j["job_id"] for j in alive}
    ok(ids == {3}, "候选池只留非技能硬约束通过的岗位", f"得到 {ids}")
    ok(3 in ids, "技能未命中的岗位仍在候选池（技能判定是语义层要改写的部分）")


# ---------- 6 语义判定按技能去重，不是技能 × 岗位 ----------
def part_unique_skill_units() -> None:
    """同一技能被多个岗位要求时，只判一次，结果回填到每个岗位。

    实测：原来按 (技能, 岗位) 展开是 408 个组合，被 MAX_PAIRS=40 截断后
    只剩 10%。改成按技能判定后是 141 条，全部送进模型。
    """
    from app.match.semantic_judge import _missed_skills

    profile = {"skills": [{"name": "Java"}]}
    jobs = [
        {"job_id": 1, "must_have_skills": ["Kafka", "Java"]},
        {"job_id": 2, "must_have_skills": ["Kafka"]},
        {"job_id": 3, "must_have_skills": ["Kafka", "Redis"]},
    ]
    missed = _missed_skills(profile, jobs)
    ok(set(missed) == {"Kafka", "Redis"},
       "未命中技能按技能去重", f"得到 {sorted(missed)}")
    ok(sorted(missed.get("Kafka") or []) == [1, 2, 3],
       "「Kafka」记录了所有要求它的岗位", f"得到 {missed.get('Kafka')}")
    ok(missed.get("Redis") == [3], "「Redis」只挂在要求它的岗位")


# ---------- 7 能力类要求能被语义补上、硬技术栈不能凑数 ----------
def part_credit_not_substitutable() -> None:
    """语义补上的能力词，不能用来抵消具体技术栈的缺失。

    实测 job#227「AI训练师」：必备 10 项，语义补上 4 项能力词
    （结构化输出/工具调用/向量检索/重排序）凑到 5/10 = 50% 通过，
    而它真正缺的是 PyTorch / LangChain / LangGraph / HuggingFace。
    """
    from app.match.rules import check_must_skills, Decision

    profile = {"skills": [{"name": "Python"}], "basic": {}}
    job = {
        "job_id": 227,
        "title": "AI训练师",
        "must_have_skills": [
            "Python", "PyTorch", "LangChain", "LangGraph",
            "Hugging Face Transformers", "提示词设计",
            "结构化输出", "工具调用", "向量检索", "重排序",
        ],
    }
    # 模拟语义判定：4 项能力词判为具备
    semantic = {
        s: {"evidence": "项目证据", "reason": "能力描述对得上"}
        for s in ["结构化输出", "工具调用", "向量检索", "重排序"]
    }
    check = check_must_skills(profile, job, {}, semantic)
    ok(check.decision is Decision.REJECT,
       "缺 4 项具体技术栈时不被能力词凑数通过", f"实际 {check.decision.value}")
    ok("PyTorch" in check.detail or "具体技术栈" in check.detail,
       "否决理由点明了具体技术栈缺失", check.detail[:60])


# ---------- 8 能力类要求确实能被语义补上 ----------
def part_ability_upgradable() -> None:
    """纯能力描述类的缺失，语义补上后应当通过（这是语义层的价值所在）。"""
    from app.match.rules import check_must_skills, Decision

    profile = {"skills": [{"name": "pytest"}], "basic": {}}
    job = {
        "job_id": 204,
        "title": "软件测试实习生",
        "must_have_skills": ["Java", "自动化测试经验"],
    }
    semantic = {"自动化测试经验": {"evidence": "使用 pytest、k6 进行测试",
                              "reason": "pytest/k6 即自动化测试工具"}}
    check = check_must_skills(profile, job, {}, semantic)
    ok(check.decision is Decision.PASS,
       "能力类要求（自动化测试经验 ← pytest）语义补上后通过", check.detail[:60])


def main() -> int:
    for fn in (
        part_version_suffix,
        part_concrete_tech,
        part_title_core,
        part_credential_filter,
        part_candidate_pool,
        part_unique_skill_units,
        part_credit_not_substitutable,
        part_ability_upgradable,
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
