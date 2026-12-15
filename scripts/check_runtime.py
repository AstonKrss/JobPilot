"""Bounded ReAct 的回归（2026-12-15）。

用户质疑原话
    「你为什么不肯做plan react呢 可以是改进版啊 如果出口有限
      要不然长任务你怎么跑请问呢」

这个脚本验证的是「改进版」到底改进了什么、出口在哪：
    1. 正常路径：不调重规划，成本不变
    2. 失败时重规划，且**次数有上限**
    3. 预算（步数/调用/耗时）都能硬停
    4. 结果不符合预期也算需要重规划（不只是"失败"）
    5. revise 追加的步骤能被执行
    6. ask_user 会停下来等用户，不是自己硬做
    7. 重规划模型挂了 → 保守 continue，不整条链崩

全部用桩，不调真实模型 —— 这个脚本要能在 CI 里秒级跑完。

用法：
    .venv/Scripts/python.exe scripts/check_runtime.py
"""

from __future__ import annotations

import asyncio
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


def make_plan(*types: str):
    from app.chat.planner import Plan, Step

    steps = [
        Step(index=i, type=t, why=f"测试步骤 {t}", run_if="always")
        for i, t in enumerate(types, start=1)
    ]
    return Plan(steps=steps, goal="测试目标")


def run(coro):
    return asyncio.run(coro)


# ---------- 1 正常路径不调重规划 ----------
def part_happy_path() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    calls = {"replan": 0, "steps": 0}

    async def step_runner(step, state, notify):
        calls["steps"] += 1
        step.status = "done"
        step.detail = "ok"
        return Health(ok=True, goal_met=True, note="一切正常")

    async def replanner(state):
        calls["replan"] += 1
        return {"kind": "continue"}

    state = RunState(plan=make_plan("search", "tailor", "reply"), budget=Budget())
    out = run(run_bounded(state, step_runner, replanner=replanner))

    ok(calls["steps"] == 3, f"三步都执行了（实际 {calls['steps']}）")
    ok(calls["replan"] == 0, f"正常路径不调重规划（实际 {calls['replan']} 次）")
    ok(out.finished_reason == "全部步骤已完成", f"结束原因是完成（实际 {out.finished_reason!r}）")


# ---------- 2 失败触发重规划 ----------
def part_failure_triggers_replan() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    calls = {"replan": 0}
    seq = {"n": 0}

    async def step_runner(step, state, notify):
        seq["n"] += 1
        if step.type == "discover":
            step.status = "failed"
            step.detail = "来源全挂"
            return Health(ok=False, goal_met=False, note="来源全挂")
        step.status = "done"
        return Health(ok=True, goal_met=True, note="ok")

    async def replanner(state):
        calls["replan"] += 1
        return {"kind": "continue", "reason": "后续步骤不依赖它"}

    state = RunState(
        plan=make_plan("search", "discover", "reply"), budget=Budget()
    )
    out = run(run_bounded(state, step_runner, replanner=replanner))

    ok(calls["replan"] == 1, f"失败触发一次重规划（实际 {calls['replan']}）")
    ok(out.finished_reason == "全部步骤已完成", "失败后仍把后续步骤跑完")


# ---------- 3 结果未达标也算需要重规划 ----------
def part_unmet_goal_triggers_replan() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    calls = {"replan": 0}

    async def step_runner(step, state, notify):
        step.status = "done"
        # 成功但没达到预期：检索跑通了，但 0 个对口岗位
        return Health(ok=True, goal_met=False, note="扫描 191 个，0 个对口")

    async def replanner(state):
        calls["replan"] += 1
        return {"kind": "continue"}

    state = RunState(plan=make_plan("search", "reply"), budget=Budget())
    run(run_bounded(state, step_runner, replanner=replanner))

    ok(calls["replan"] >= 1, f"结果未达标也触发重规划（实际 {calls['replan']}）")


# ---------- 4 重规划次数上限 ----------
def part_replan_limit() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    calls = {"replan": 0}

    async def step_runner(step, state, notify):
        step.status = "done"
        return Health(ok=True, goal_met=False, note="一直不达标")

    async def replanner(state):
        calls["replan"] += 1
        return {"kind": "continue"}

    # 6 步 + 上限 2 次重规划 → 第 3 次该停
    state = RunState(
        plan=make_plan("search", "search", "search", "search", "search", "reply"),
        budget=Budget(max_replans=2),
    )
    out = run(run_bounded(state, step_runner, replanner=replanner))

    ok(calls["replan"] == 2, f"重规划被上限截住（实际 {calls['replan']}）")
    ok("重规划次数已达上限" in out.finished_reason, f"结束原因说明了上限（{out.finished_reason!r}）")


# ---------- 5 步数上限 ----------
def part_step_limit() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    async def step_runner(step, state, notify):
        step.status = "done"
        return Health(ok=True, goal_met=True, note="ok")

    state = RunState(
        plan=make_plan("search", "tailor", "discover", "update_profile", "reply"),
        budget=Budget(max_steps=2),
    )
    out = run(run_bounded(state, step_runner))

    ok(any(s.status == "pending" for s in state.plan.steps), "步数上限留下未执行步骤")
    ok("步数已达上限" in out.finished_reason, f"结束原因说明了步数（{out.finished_reason!r}）")


# ---------- 6 耗时上限 ----------
def part_time_budget() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    async def step_runner(step, state, notify):
        # 模拟慢步骤：直接把预算的起始时间往前挪
        state.budget.started_at -= 100
        step.status = "done"
        return Health(ok=True, goal_met=True, note="ok")

    state = RunState(
        plan=make_plan("search", "tailor", "reply"),
        budget=Budget(max_seconds=10),
    )
    out = run(run_bounded(state, step_runner))

    ok("耗时已达上限" in out.finished_reason, f"耗时上限生效（{out.finished_reason!r}）")


# ---------- 7 revise 追加步骤能执行 ----------
def part_revise_appends() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    seen: list[str] = []

    async def step_runner(step, state, notify):
        seen.append(step.type)
        step.status = "done"
        # 第一次 search 未达标 → 重规划追加一个 discover
        if step.type == "search" and len(seen) == 1:
            return Health(ok=True, goal_met=False, note="0 个对口")
        return Health(ok=True, goal_met=True, note="ok")

    async def replanner(state):
        return {
            "kind": "revise",
            "reason": "库里没有，去官网抓",
            "steps": [{"type": "discover", "why": "抓新岗位", "args": {"cities": ["深圳"]}}],
        }

    state = RunState(plan=make_plan("search", "reply"), budget=Budget())
    run(run_bounded(state, step_runner, replanner=replanner))

    ok("discover" in seen, f"重规划追加的步骤被执行了（实际执行 {seen}）")
    ok(seen.count("search") == 1, "原步骤没有被重复执行")
    # 插入位置：必须在 reply 之前。实测第一版追加到末尾，
    # 执行顺序变成 search → reply → discover —— 抓了新岗位却已经汇总完了
    ok(seen.index("discover") < seen.index("reply"),
       f"追加的步骤插在收尾之前（实际顺序 {seen}）")


# ---------- 8 ask_user 会停 ----------
def part_ask_user() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    async def step_runner(step, state, notify):
        step.status = "done"
        return Health(ok=True, goal_met=False, note="0 个对口")

    async def replanner(state):
        return {"kind": "ask_user", "question": "要不要放宽城市？"}

    state = RunState(plan=make_plan("search", "tailor", "reply"), budget=Budget())
    out = run(run_bounded(state, step_runner, replanner=replanner))

    ok(out.ask_user_question == "要不要放宽城市？",
       f"ask_user 记录了问题（实际 {out.ask_user_question!r}）")
    ok(out.finished_reason == "需要用户确认", f"停下来了（实际 {out.finished_reason!r}）")
    # 关键：不应该继续执行后面的 tailor
    tailors = [s for s in state.plan.steps if s.type == "tailor"]
    ok(tailors and tailors[0].status == "pending", "ask_user 后不再继续执行")


# ---------- 9 重规划模型挂了要保守继续 ----------
def part_replanner_crash() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    calls = {"n": 0}

    async def step_runner(step, state, notify):
        calls["n"] += 1
        step.status = "done"
        return Health(ok=True, goal_met=False, note="未达标")

    async def replanner(state):
        raise RuntimeError("模型挂了")

    state = RunState(plan=make_plan("search", "reply"), budget=Budget())
    out = run(run_bounded(state, step_runner, replanner=replanner))

    ok(calls["n"] == 2, f"重规划挂了不中断执行（实际跑了 {calls['n']} 步）")
    ok(out.finished_reason == "全部步骤已完成", f"正常收尾（{out.finished_reason!r}）")


# ---------- 10 计划为空不崩 ----------
def part_empty_plan() -> None:
    from app.chat.planner import Plan
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    async def step_runner(step, state, notify):
        step.status = "done"
        return Health(ok=True, goal_met=True)

    state = RunState(plan=Plan(steps=[], goal="空计划"), budget=Budget())
    out = run(run_bounded(state, step_runner))

    ok(out.finished_reason == "全部步骤已完成", f"空计划正常结束（{out.finished_reason!r}）")


# ---------- 11 预算序列化（checkpoint 要用） ----------
def part_checkpoint_shape() -> None:
    from app.chat.runtime import Budget, Health, RunState, run_bounded

    async def step_runner(step, state, notify):
        step.status = "done"
        return Health(ok=True, goal_met=True, note="ok")

    state = RunState(plan=make_plan("search", "reply"), budget=Budget())
    run(run_bounded(state, step_runner))
    d = state.to_dict()

    ok("goal" in d and "steps" in d and "budget" in d, "checkpoint 含 goal/steps/budget")
    ok(all("status" in s for s in d["steps"]), "checkpoint 保留了每步状态")
    ok(d["budget"]["steps_done"] == 2, f"checkpoint 记录了已执行步数（{d['budget']['steps_done']}）")


def main() -> int:
    for fn in (
        part_happy_path,
        part_failure_triggers_replan,
        part_unmet_goal_triggers_replan,
        part_replan_limit,
        part_step_limit,
        part_time_budget,
        part_revise_appends,
        part_ask_user,
        part_replanner_crash,
        part_empty_plan,
        part_checkpoint_shape,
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
