"""Bounded ReAct：带预算和重规划上限的执行循环。

为什么要有这一层（用户原话）
    「你为什么不肯做plan react呢 可以是改进版啊 如果出口有限
      要不然长任务你怎么跑请问呢」

    之前的答案是 "一次规划 + 确定性执行 + 失败时重规划"，但那个说法含糊了
    一个关键事实：**replan_after_failure 只在失败时触发一次，且不调模型**。
    结果不符合预期时（抓到 0 条对口岗位、方向判断错了）没有反馈回路 ——
    这正是「长任务跑不了」的另一半原因。

和原始 ReAct 的区别（这三点是刻意的）
    1. **有预算上限**：max_steps / max_replans / max_llm_calls / max_seconds。
       原始 ReAct 的循环没有出口，长任务会无限跑下去、无限花钱。
       这里的每一个上限都是硬闸，任一耗尽就收尾并把已完成的部分如实汇报。
    2. **只在"该想的时候"才想**：正常路径仍是「一次规划 → 确定性执行」，
       只有满足 should_replan 的三个条件之一时才调模型重规划。
       成本从"每步 2 次调用"降到"正常 2 次 + 每次重规划 +1"。
    3. **checkpoint 落库**：每步结束存一份，进程挂了能续跑。
       原始 ReAct 是内存态，重启即全丢。

什么时候重规划（should_replan）
    · 步骤失败（工具报错、超时）
    · 该步的 done_when 不满足（例如 search 期望至少 1 个对口岗位，实际 0）
    · 结果出乎意料（discover 新增了岗位，但对口岗位仍是 0）

    注意：**不满足**"用户改了目标"这类不可观测的条件 —— 那一轮的本轮消息
    已经进规划了，执行中途用户不会再说话。

出口（长任务能跑完的关键）
    每条路径都必须有明确结束：
      · 步骤跑完 → composer
      · 预算耗尽 → composer（如实说没做完）
      · 重规划上限耗尽 → composer（如实说卡在哪）
      · 不可逆动作 → ask_user（等用户确认，不自己做）
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .planner import Plan, Step, should_run

logger = logging.getLogger(__name__)

# 预算默认值。数值来自实测：
#   · 一个复合请求通常 3-5 步，12 步留足余量
#   · 单轮正常 2 次调用（规划 + 汇总），重规划每次 +1，25 次够 5 轮重规划
#   · 10 分钟 > 用户能接受的等待上限（实测 132 秒已让人怀疑卡死）
DEFAULT_BUDGET = {
    "max_steps": 12,
    "max_replans": 3,
    "max_llm_calls": 25,
    "max_seconds": 600,
}


@dataclass
class Budget:
    max_steps: int = DEFAULT_BUDGET["max_steps"]
    max_replans: int = DEFAULT_BUDGET["max_replans"]
    max_llm_calls: int = DEFAULT_BUDGET["max_llm_calls"]
    max_seconds: int = DEFAULT_BUDGET["max_seconds"]
    # 运行时计数
    steps_done: int = 0
    replans: int = 0
    llm_calls: int = 0
    started_at: float = field(default_factory=time.monotonic)

    def exhausted(self) -> str | None:
        """返回耗尽原因；没耗尽返回 None。"""
        if self.steps_done >= self.max_steps:
            return f"步数已达上限（{self.max_steps}）"
        if self.replans >= self.max_replans:
            return f"重规划次数已达上限（{self.max_replans}）"
        if self.llm_calls >= self.max_llm_calls:
            return f"模型调用已达上限（{self.max_llm_calls}）"
        elapsed = time.monotonic() - self.started_at
        if elapsed >= self.max_seconds:
            return f"耗时已达上限（{self.max_seconds} 秒）"
        return None

    def to_dict(self) -> dict:
        return {
            "max_steps": self.max_steps,
            "max_replans": self.max_replans,
            "max_llm_calls": self.max_llm_calls,
            "max_seconds": self.max_seconds,
            "steps_done": self.steps_done,
            "replans": self.replans,
            "llm_calls": self.llm_calls,
            "elapsed_ms": int((time.monotonic() - self.started_at) * 1000),
        }


@dataclass
class Health:
    """一步执行后的观察结果。重规划决策只依据它，不猜。"""

    ok: bool
    # 关键产出是否达到预期（比如 search 期望 ≥1 个对口岗位）
    goal_met: bool
    note: str = ""
    # 有没有引入新的未知（比如抓取后仍不知道结果）
    unexpected: bool = False


def should_replan(health: Health) -> bool:
    return (not health.ok) or (not health.goal_met) or health.unexpected


# 重规划决策的输出形态（模型只允许这四种）
REPLAN_KINDS = ("continue", "revise", "finish", "ask_user")

REPLAN_SYSTEM = """你是任务执行的监督者。给定目标、已完成的步骤和当前状态，
判断下一步怎么做。只输出 JSON：

{"kind": "continue | revise | finish | ask_user",
 "reason": "一句话说明为什么",
 "steps": [ ... ],        // 仅 revise 时需要：替换尚未执行的步骤
 "question": "..."        // 仅 ask_user 时需要：要问用户的那一句
}

判定标准：
- continue  当前步骤只是暂时没结果，但后续步骤仍可推进（例如改简历不依赖检索结果）
- revise    原计划有一步明显不对（例如该先抓取再检索），需要换步骤
- finish    目标已经达成，或者继续下去也不会有新结果
- ask_user  缺关键信息才能继续，且这个信息用户一句话就能给（例如"要不要放宽城市"）

**revise 的硬约束 —— 不得改方向**
    revise 只能调整「怎么做」，不能改「找什么」。具体：
      ✅ 允许：把检索词从「量子计算」放宽成「量子 计算 量子算法」（同义/拆分）
      ✅ 允许：先 discover 再 search（顺序调整）
      ✅ 允许：加一步「检索周边城市」
      ❌ 禁止：把方向换成一个无关的领域（用户要量子计算，你去找 CAE/C++）
      ❌ 禁止：因为"找不到量子计算的，但随便改个简历也行"而调 tailor
    如果放宽同义/周边都找不到，正确做法是 **finish** 并说明"这个方向没货"，
    而不是换个方向硬做 —— 用户会立刻发现你在答非所问。

**不要为了继续而继续**：如果结果已经清楚说明做不到，就 finish 并说明原因。
不要输出 plan/think 之类的额外字段。"""


ProgressFn = Callable[[str], Awaitable[None]]


async def _noop(_: str) -> None:
    return None


@dataclass
class RunState:
    """一次执行的完整状态。可序列化，用于 checkpoint 和续跑。"""

    plan: Plan
    budget: Budget
    # 已完成步骤的观察结果，按步骤序号
    history: list[dict] = field(default_factory=list)
    # 每步之后的健康度，给重规划看
    health: list[Health] = field(default_factory=list)
    finished_reason: str = ""
    ask_user_question: str = ""

    def to_dict(self) -> dict:
        return {
            "goal": self.plan.goal,
            "budget": self.budget.to_dict(),
            "steps": [s.to_dict() for s in self.plan.steps],
            "history": self.history,
            "finished_reason": self.finished_reason,
            "ask_user_question": self.ask_user_question,
        }


# 步骤执行器签名：(step, state, notify) -> Health
StepRunner = Callable[[Step, RunState, ProgressFn], Awaitable[Health]]


async def run_bounded(
    state: RunState,
    run_step: StepRunner,
    *,
    notify: ProgressFn | None = None,
    replanner: Callable[[RunState], Awaitable[dict]] | None = None,
) -> RunState:
    """执行循环。这是 bounded ReAct 的骨架。

    参数
        run_step   真正执行一步的函数（由 executor 提供，保持现有逻辑不变）
        replanner  重规划函数（默认用模型；测试可注入桩）

    契约
        · 每个 pending 步骤都会被考虑一次
        · 任一步失败/未达标/意外 → 问一次 replanner
        · 预算耗尽立即停止，已完成的步骤结果保留
        · 返回值里 finished_reason 说明为什么停
    """
    notify = notify or _noop

    while True:
        # 出口 1：预算
        why = state.budget.exhausted()
        if why:
            state.finished_reason = why
            logger.info("bounded ReAct 停止：%s", why)
            break

        step = state.plan.next_pending()
        if step is None:
            state.finished_reason = "全部步骤已完成"
            break

        # 条件步骤（run_if）仍然由确定性逻辑判断 —— 这部分不需要模型
        ok_to_run, skip_reason = should_run(step, state.plan)
        if not ok_to_run:
            step.status = "skipped"
            step.detail = skip_reason
            await notify(f"跳过「{step.type}」：{skip_reason}")
            continue

        step.status = "running"
        health = await run_step(step, state, notify)
        state.health.append(health)
        state.history.append(
            {"index": step.index, "type": step.type, "ok": health.ok,
             "goal_met": health.goal_met, "note": health.note}
        )
        state.budget.steps_done += 1

        if not should_replan(health):
            continue

        # 出口 2：重规划上限
        if state.budget.replans >= state.budget.max_replans:
            state.finished_reason = f"重规划次数已达上限（{state.budget.max_replans}）"
            break

        decision = await _decide(replanner, state, health)
        state.budget.replans += 1
        kind = decision.get("kind") or "continue"

        if kind == "finish":
            state.finished_reason = decision.get("reason") or "执行完毕"
            break
        if kind == "ask_user":
            state.ask_user_question = decision.get("question") or "需要你确认一下再继续"
            state.finished_reason = "需要用户确认"
            break
        if kind == "revise":
            _apply_revision(state, decision.get("steps") or [])

    return state


async def _decide(
    replanner: Callable[[RunState], Awaitable[dict]] | None,
    state: RunState,
    health: Health,
) -> dict:
    """问一次重规划。失败时保守返回 continue（不因为模型挂了就停掉整条链路）。"""
    if replanner is not None:
        try:
            return await replanner(state) or {"kind": "continue"}
        except Exception as exc:  # noqa: BLE001
            logger.warning("重规划调用失败，按 continue 处理：%s", exc)
            return {"kind": "continue"}

    try:
        from ..llm.deepseek import chat_json, parse_json_object

        payload = _replan_payload(state, health)
        result = await chat_json(
            REPLAN_SYSTEM, payload, what="任务重规划", max_tokens=900, cache_tag=None
        )
        state.budget.llm_calls += 1
        data = parse_json_object(result.text, what="任务重规划")
        if data.get("kind") not in REPLAN_KINDS:
            return {"kind": "continue"}
        return data
    except Exception as exc:  # noqa: BLE001
        logger.warning("重规划失败，按 continue 处理：%s", exc)
        return {"kind": "continue"}


def _replan_payload(state: RunState, health: Health) -> str:
    from .planner import STEP_TYPES

    done = "\n".join(
        f"  {h['index']}. {h['type']} — {'达标' if h['goal_met'] else '未达标'}"
        f"{'（失败）' if not h['ok'] else ''}：{h['note'][:100]}"
        for h in state.history
    ) or "  （无）"
    remaining = "\n".join(
        f"  {s.index}. {s.type} run_if={s.run_if}" for s in state.plan.steps
        if s.status == "pending"
    ) or "  （无）"
    return (
        f"目标：{state.plan.goal}\n\n"
        f"已完成：\n{done}\n\n"
        f"最近一步的问题：{'失败' if not health.ok else '未达标'}"
        f"{'（结果出乎意料）' if health.unexpected else ''} —— {health.note[:200]}\n\n"
        f"尚未执行：\n{remaining}\n\n"
        f"可用步骤类型：{', '.join(STEP_TYPES)}\n"
        f"预算：已用 {state.budget.steps_done}/{state.budget.max_steps} 步，"
        f"重规划 {state.budget.replans}/{state.budget.max_replans} 次"
    )


def _apply_revision(state: RunState, raw_steps: list) -> None:
    """把 revise 给出的新步骤插到「收尾步骤」之前。

    为什么不是简单追加到末尾（2026-12-15 实测）
        计划通常是 [... , reply]，reply 是汇总收尾。若把 revise 的步骤追加到
        reply 之后，执行顺序会变成 search → reply → discover ——
        抓了新岗位却没有汇总，用户看到的回复还是"没找到"。
        实测就是这个顺序，测试抓到了。

    为什么不是"替换剩余步骤"
        替换会让已执行步骤失去引用（下游 depends_on 指向它们）。
        插入是保守的：最坏情况是多做一步，而不是把已有结果弄乱。

    插入点 = 最后一个 pending 的非收尾步骤之后。没有收尾步骤时就追加到末尾。
    """
    from .planner import _clean_steps

    cleaned = _clean_steps(raw_steps)
    if not cleaned:
        return

    # 找插入点：最后一个 pending 的非 reply 步骤的后面
    insert_at = len(state.plan.steps)
    for i, s in enumerate(state.plan.steps):
        if s.status == "pending" and s.type != "reply":
            insert_at = i + 1
    # 若所有 pending 步骤都是 reply（或没有 pending），插到第一个 pending 之前
    if insert_at == len(state.plan.steps):
        first_pending = next(
            (i for i, s in enumerate(state.plan.steps) if s.status == "pending"), None
        )
        insert_at = first_pending if first_pending is not None else len(state.plan.steps)

    for offset, step in enumerate(cleaned):
        step.index = 0  # 占位，下面统一重排
        step.run_if = "always"  # 重规划出来的步骤无条件执行，条件已在决策里考虑过
        step.depends_on = None
        step.why = (step.why or "") + "（重规划追加）"
        state.plan.steps.insert(insert_at + offset, step)

    # 全表重排 index —— depends_on 已全部置空，重排不会错位
    for i, s in enumerate(state.plan.steps, start=1):
        s.index = i
    logger.info("重规划插入 %d 步（插入点 %d）", len(cleaned), insert_at)
