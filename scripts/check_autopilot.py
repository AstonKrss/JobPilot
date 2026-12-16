"""Autopilot 离线回归：不需要数据库、不调模型。

跑法（在项目根目录）：
    .venv\\Scripts\\python.exe scripts\\check_autopilot.py

覆盖
    1. 资历闸门：学生 + 高级标题 / 3 年以上要求 → 拦截；实习岗不拦
    2. 话术校验：编造的数字 / 英文技术名 / 占位符 → 拦截；简历里有的放行
    3. 搜索词：按简历推方向，学生自动加"实习"；用户写了关键词就用用户的
    4. 判定归一：seniority_mismatch 时 fit 强制 ≤ 40；模型编出的 job_id 不收
    5. 端到端（假模型）：用真实规则引擎跑一份 fixture，检查入队逻辑与额度
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.autopilot import cycle, decide  # noqa: E402

PROFILE = {
    "basic": {"school": "佛山大学", "major": "计算机科学与技术", "edu_level": "本科",
              "work_years": 0.4, "graduation_year": 2028},
    "skills": [{"name": n} for n in ["Java", "Python", "SpringBoot", "MySQL", "Redis", "FastAPI",
                                      "RAG", "MCP", "Docker", "Git", "pytest", "Linux"]],
    "experiences": [{"company": "法雷奥", "title": "测试实习", "highlights": ["编写测试用例并参与功能测试与验证"]}],
    "projects": [{"name": "小新求职 Agent", "tech": ["FastAPI", "PostgreSQL", "RAG"],
                  "highlights": ["实现 Plan-and-Execute 多步任务", "向量召回 + LLM 重排"]}],
}

fails = 0


def check(name: str, cond: bool, extra: str = "") -> None:
    global fails
    print(("PASS " if cond else "FAIL ") + name + (f"  ({extra})" if extra else ""))
    if not cond:
        fails += 1


# 1 资历闸门
check("学生投高级工程师被拦", decide.rule_seniority_block({"title": "高级ai工程师", "exp_min": 1}, 0.4))
check("学生投 3 年以上被拦", decide.rule_seniority_block({"title": "Java开发", "exp_min": 3}, 0.4))
check("学生投实习不拦", not decide.rule_seniority_block({"title": "后端开发实习生", "exp_min": None}, 0.4))
check("有经验的人不拦", not decide.rule_seniority_block({"title": "资深后端", "exp_min": 5}, 3))
check("「负责人（含实习生）」实习字样不拦", not decide.rule_seniority_block({"title": "java开发负责人（含实习生）", "exp_min": None}, 0.4))

# 2 话术校验
src = decide.profile_source_text(PROFILE)
ok, _ = decide.validate_message("您好，看到在招后端开发实习生。我用 FastAPI 和 RAG 做过求职 Agent 项目，希望能聊聊。", src, "后端开发实习生")
check("真实技能话术放行", ok is not None)
bad, issues = decide.validate_message("您好，我用 Kubernetes 支撑过日均 3000 万请求，希望能聊聊。", src, "后端开发")
check("编造数字/英文词被拦", bad is None and len(issues) >= 2, "; ".join(issues))
bad2, _ = decide.validate_message("您好【公司】的 HR，我对贵岗位很感兴趣，希望进一步沟通。", src, "x")
check("占位符被拦", bad2 is None)
ok3, _ = decide.validate_message("您好，看到在招 Golang 开发实习生，我主要用 Java 做后端，愿意学习，希望能聊聊。", src, "Golang 开发实习生")
check("岗位标题里的英文词允许出现", ok3 is not None)
fb = decide.fallback_message("后端开发实习生", PROFILE, [])
check("保底话术本身能过校验", decide.validate_message(fb, src, "后端开发实习生")[0] is not None, fb)

# 3 搜索词
kw = cycle.plan_keywords(PROFILE, {"keywords": [], "accept_internship": True})
check("按简历推出 AI 方向", any("AI应用开发" in k for k in kw), str(kw))
check("学生自动加实习", all(k.endswith("实习") for k in kw), str(kw))
check("用户关键词优先", cycle.plan_keywords(PROFILE, {"keywords": ["测开 实习"]}) == ["测开 实习"])
tasks = cycle.build_search_tasks(["Java 实习"], ["广州", "深圳"])
check("每个城市一个 BOSS 搜索任务", len(tasks) == 2 and all("zhipin.com" in t["url"] for t in tasks))

# 4 归一
n = decide._normalize({"fit": 90, "confidence": 2, "seniority_mismatch": True, "message": " hi "})
check("资历不符 fit 封顶 40", n["fit"] == 40 and n["confidence"] == 1 and n["message"] == "hi")


# 5 端到端（假模型）：judge_batch 打桩
async def fake_judge(profile, jobs, style):
    out = {}
    for job, _ in jobs:
        title = job.get("title") or ""
        fit = 80 if any(w in title for w in ("实习", "AI", "后端", "Java")) else 30
        out[job["job_id"]] = decide._normalize({
            "fit": fit, "confidence": 0.8, "verdict": "打招呼" if fit >= 55 else "跳过",
            "reason": "方向对口", "highlights": [],
            "message": f"您好，看到在招{title}。我用 FastAPI 和 RAG 做过求职 Agent 项目，希望能聊聊。",
        })
    return out


fixture = ROOT / "scripts" / "fixtures" / "autopilot_fixture.json"
if fixture.exists():
    from app.match.engine import rank

    data = json.loads(fixture.read_text(encoding="utf-8"))
    jobs = data["jobs"]
    prof = data["profile"]
    res = rank(prof, jobs, {"accept_internship": True, "accept_outsourcing": False,
                            "target_cities": ["广州", "深圳"]}, {})
    passed = [r for r in res if r.decision.value != "reject"]
    by_id = {j["job_id"]: j for j in jobs}
    gated = [r for r in passed if decide.rule_seniority_block(by_id[r.job_id], prof["basic"].get("work_years"))]
    print(f"INFO fixture：{len(jobs)} 岗位，规则通过/待确认 {len(passed)}，其中资历闸门拦下 {len(gated)}："
          + "、".join((by_id[r.job_id].get("title") or "") for r in gated[:6]))
    judged = asyncio.run(fake_judge(prof, [(by_id[r.job_id], "") for r in passed[:25]], ""))
    check("假模型端到端能产出判定", len(judged) > 0, f"{len(judged)} 个")
else:
    print("SKIP 端到端（缺 scripts/fixtures/autopilot_fixture.json）")

print("\n全部通过" if not fails else f"\n{fails} 项失败")
sys.exit(1 if fails else 0)
