"""多步任务的 plan 清洗与条件分支回归。

覆盖两个 2026-12-14 白盒审计实测出来的 P1：
  1. 非法步骤被丢弃后 depends_on 错位 → 条件步骤指向自己 → 改简历静默跳过
  2. discover 抓到新岗后重检索，结果没写回 search step → has_results 读到旧结果

用法： python scripts/check_plan_rewire.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

results: list[bool] = []


def ok(cond: bool, name: str) -> None:
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}")


def main() -> int:
    from app.chat.planner import _clean_steps, should_run

    # ---- 1 非法步骤被丢弃后，depends_on 要跟着重排 ----
    raw = [
        {"type": "search", "args": {"intent": "后端"}},
        {"type": "bogus_step", "args": {}},
        {"type": "tailor", "args": {"job_id": 1}, "run_if": "has_results", "depends_on": 1},
        {"type": "reply", "args": {}},
    ]
    steps = _clean_steps(raw)
    ok([s.type for s in steps] == ["search", "tailor", "reply"],
       f"非法步骤被丢弃（得到 {[s.type for s in steps]}）")

    tailor = next(s for s in steps if s.type == "tailor")
    ok(tailor.depends_on == 1,
       f"tailor.depends_on 重排到 1（实际 {tailor.depends_on}）")

    # 依赖指向自己/后面时必须置空，否则 should_run 永远判 pending
    raw2 = [
        {"type": "search", "args": {"intent": "后端"}},
        {"type": "tailor", "args": {}, "run_if": "has_results", "depends_on": 5},
    ]
    steps2 = _clean_steps(raw2)
    ok(steps2[1].depends_on is None, "无法映射的依赖置空（不指向自己）")

    # ---- 2 has_results 读的是 step.result，不是 last_search ----
    # 构造一个"首轮 0 命中、重检索后有 1 个命中"的场景
    steps3 = _clean_steps([
        {"type": "search", "args": {"intent": "后端"}},
        {"type": "tailor", "args": {}, "run_if": "has_results", "depends_on": 1},
    ])
    search_step, tailor_step = steps3[0], steps3[1]

    # 首轮：没有方向命中
    search_step.result = {"direction_hits": 0, "jobs": []}
    search_step.status = "done"
    from app.chat.planner import Plan
    plan = Plan(steps=steps3, goal='test')
    run, detail = should_run(tailor_step, plan)
    ok(run is False, f"首轮 0 命中 → 跳过改简历（{detail[:24]}）")

    # 重检索后：有方向命中（模拟 executor 写回 step.result）
    search_step.result = {"direction_hits": 2, "jobs": [{"id": 1}, {"id": 2}]}
    run2, detail2 = should_run(tailor_step, plan)
    ok(run2 is True, f"重检索有命中 → 应执行改简历（{detail2[:24]}）")

    passed = sum(results)
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
