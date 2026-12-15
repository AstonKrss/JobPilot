"""多步任务的执行器：逐步跑，按条件跳过，失败重规划，最后汇总。

与 chat/agent.py 的关系
    handle_message 是**单目标**路径（一次规划定一个出口）。
    这里是**多目标**路径：先判断"这句话要几件事"，再逐件执行。

    入口在 agent.py 里：如果任务规划器判断「steps > 1」，就走这里；
    否则走原来的单目标路径。这样既有新能力，又不破坏已验证的旧行为。

执行语义
    · run_if=empty_results 的步骤：上一步 search 能投数为 0 时才执行
      （对应「库里没有就去官网抓」）
    · depends_on：后续步骤要用前面步骤的产物（如 tailor 要 search 的 job_id）
    · 某步失败 → 调 planner.replan_after_failure 决定跳过哪些下游
    · 全程不循环：步骤数是规划时定死的，执行一遍就结束
      （这正是用户要的「不要循环」——但比原来多了一步"条件分支"）

为什么不在执行中途再调模型
    用户明确说过「最多 4 次 LLM 调用，不是循环」。这里的模型调用是：
      1. 任务规划（1 次）
      2. 汇总回复（1 次）
    search / discover / tailor / update_profile 都是确定性代码。
    整条链路固定 2 次模型调用，与步骤数无关。
"""

from __future__ import annotations

import logging
from typing import Awaitable, Callable

from . import tools
from .planner import Plan, Step, replan_after_failure, should_run

logger = logging.getLogger(__name__)

ProgressFn = Callable[[str], Awaitable[None]]


async def _noop(_: str) -> None:
    return None


# 描述每个步骤类型的人话标签（用于进度推送）
STEP_LABELS = {
    "search": "检索岗位",
    "discover": "主动去官网找新岗位",
    "tailor": "按岗位定制简历",
    "update_profile": "更新求职偏好",
    "reply": "整理结果",
}


async def execute_plan(
    plan: Plan,
    *,
    user_text: str,
    conversation_id: int | None = None,
    notify: ProgressFn | None = None,
) -> dict:
    """执行计划，返回 {reply, jobs, steps, plan, ok}。

    返回值结构对齐 handle_message 的返回，方便上层统一处理。
    """
    notify = notify or _noop
    jobs_out: list[dict] = []
    blocked_out: list[dict] = []
    lines: list[str] = []
    last_search: dict | None = None
    tailor_result: dict | None = None
    profile_notes: list[str] = []
    discover_note = ""

    for step in plan.steps:
        if step.status != "pending":
            continue

        # 条件判断
        ok_to_run, skip_reason = should_run(step, plan)
        if not ok_to_run:
            step.status = "skipped"
            step.detail = skip_reason
            await notify(f"跳过「{STEP_LABELS.get(step.type, step.type)}」：{skip_reason}")
            continue

        step.status = "running"
        label = STEP_LABELS.get(step.type, step.type)
        await notify(f"{label}…")

        try:
            if step.type == "search":
                res = _do_search(step, plan, last_search, user_text)
                if res["ok"]:
                    data = res["data"]
                    last_search = data
                    jobs_out = data.get("jobs") or []
                    blocked_out = data.get("blocked") or []
                    step.result = data
                    step.status = "done"
                    step.detail = res["note"]
                    lines.append(f"检索：{res['note']}")
                    await notify(res["note"])
                else:
                    plan = replan_after_failure(plan, step, res["error"] or "")
                    await notify(f"检索失败：{res['error']}")

            elif step.type == "discover":
                res = await tools.discover_jobs(
                    cities=(step.args.get("cities") or (last_search or {}).get("cities") or []),
                    notify=notify,
                )
                if res["ok"]:
                    data = res["data"]
                    step.result = data
                    step.status = "done"
                    step.detail = res["note"]
                    discover_note = res["note"]
                    new_count = data.get("new_count", 0)
                    lines.append(f"主动发现：{res['note']}")
                    # 抓到了新岗位：自动重跑一次检索（这才是"抓完入库再查"）
                    if new_count:
                        await notify(f"新抓到 {new_count} 个岗位，重新检索…")
                        if last_search is not None:
                            rerun = tools.search_jobs(
                                intent=step.args.get("intent")
                                or (last_search.get("intent") or ""),
                                cities=last_search.get("cities") or [],
                                salary_min_daily=last_search.get("salary_min_daily"),
                            )
                            if rerun["ok"]:
                                last_search = rerun["data"]
                                jobs_out = rerun["data"].get("jobs") or []
                                blocked_out = rerun["data"].get("blocked") or []
                                lines.append(f"重新检索：{rerun['note']}")
                                await notify(rerun["note"])
                                # 关键：重检索结果必须写回 search step。
                                # 下游步骤的 run_if 读的是 plan.steps[i].result
                                # （planner.should_run 里的 ref.result），
                                # 只更新 last_search 的话，「has_results」判断
                                # 看到的还是首轮那个"0 个方向命中"的旧结果 ——
                                # 实测导致「抓到了、也重新查到了，但改简历被跳过」，
                                # 而这正是 planner 文档里用户原话的场景。
                                for prev in plan.steps:
                                    if prev.type == "search" and prev.index < step.index:
                                        prev.result = rerun["data"]
                                        if prev.status == "done":
                                            prev.detail = rerun["note"]
                else:
                    plan = replan_after_failure(plan, step, res["error"] or "")
                    await notify(f"主动发现未成功：{res['error']}")

            elif step.type == "tailor":
                job_id = step.args.get("job_id")
                if not job_id and last_search:
                    top = last_search.get("jobs") or []
                    job_id = top[0]["job_id"] if top else None
                if not job_id:
                    step.status = "skipped"
                    step.detail = "没有可投的岗位，跳过定制简历"
                    await notify(step.detail)
                    continue
                res = await tools.tailor_resume(
                    job_id=int(job_id),
                    resume_id=(last_search or {}).get("resume_id"),
                )
                if res["ok"]:
                    tailor_result = res["data"]
                    step.result = tailor_result
                    step.status = "done"
                    step.detail = res["note"]
                    lines.append(
                        f"定制简历：{res['note']}"
                        + (f"（{len(tailor_result.get('rejected') or [])} 处改动被拒）"
                           if tailor_result.get("rejected") else "")
                    )
                    await notify(res["note"])
                else:
                    plan = replan_after_failure(plan, step, res["error"] or "")
                    await notify(f"定制简历失败：{res['error']}")

            elif step.type == "update_profile":
                res = tools.update_profile(
                    key=str(step.args.get("key") or ""),
                    value=step.args.get("value"),
                    modality=str(step.args.get("modality") or "additive"),
                )
                if res["ok"]:
                    step.result = res["data"]
                    step.status = "done"
                    step.detail = res["note"]
                    profile_notes.append(res["note"])
                    lines.append(res["note"])
                    await notify(res["note"])
                else:
                    plan = replan_after_failure(plan, step, res["error"] or "")
                    await notify(f"更新偏好失败：{res['error']}")

            elif step.type == "reply":
                # reply 这一步不调模型：汇总由调用方（agent.py）用 compose 生成。
                # 这里只把状态标成 done，让后续逻辑知道计划跑完了。
                step.status = "done"
                step.detail = "汇总交给对话层"

            else:  # pragma: no cover - planner 已过滤未知类型
                step.status = "skipped"
                step.detail = f"未知步骤类型：{step.type}"

        except Exception as exc:  # noqa: BLE001 - 单步失败不该中断整条计划
            logger.exception("步骤 %s 执行异常", step.type)
            plan = replan_after_failure(plan, step, f"{type(exc).__name__}: {exc}")
            await notify(f"「{label}」出错：{exc}")

    return {
        "jobs": jobs_out,
        "blocked": blocked_out,
        "plan": plan.summary(),
        "lines": lines,
        "last_search": last_search,
        "tailor": tailor_result,
        "profile_notes": profile_notes,
        "discover_note": discover_note,
        "ok": any(s.status == "done" for s in plan.steps),
    }


# 方向词表：从用户原话里抽"想找什么"。只覆盖招聘里高频的方向，
# 抽不到就返回空（此时调用方按空处理，和原行为一致）。
_INTENT_WORDS = (
    "后端", "前端", "全栈", "服务端", "客户端", "移动端", "算法", "数据",
    "测试", "运维", "DevOps", "devops", "安全", "嵌入式", "驱动", "硬件",
    "产品经理", "产品", "运营", "设计", "UI", "UX", "视觉",
    "AI", "人工智能", "机器学习", "深度学习", "大模型", "NLP", "CV",
    "Java", "Python", "Go", "C++", "C#", "PHP", "Ruby", "Rust", "Node",
    "React", "Vue", "Android", "iOS", "Flutter",
)


def _intent_from_resume() -> str:
    """从主简历的技能里推方向。用户没明说方向时的兜底。

    取技能里第一个能映射到方向词的那个（词表按招聘高频度排），
    不多取 —— 方向给太多等于没给方向。
    """
    try:
        from ..db import match_repo, repo
        from ..db.pool import get_pool

        with get_pool().connection() as conn:
            rid = repo.get_default_resume_id(conn)
            profile = match_repo.get_current_profile(conn, rid) if rid else None
        names = [(x.get("name") or "") if isinstance(x, dict) else str(x)
                 for x in ((profile or {}).get("skills") or [])]
    except Exception:  # noqa: BLE001 - 推不出来就让调用方按空处理
        return ""
    # 拉丁词必须词边界（"UX" 不能命中 "Linux"，"Go" 不能命中 "Django"）——
    # 中文用子串（「自动化测试」命中「测试」是对的）
    import re as _re

    for word in _INTENT_WORDS:
        is_latin = all(not ("一" <= ch <= "鿿") for ch in word)
        for name in names:
            low = name.lower()
            if is_latin:
                if _re.search(r"(?<![a-z0-9])" + _re.escape(word.lower()) + r"(?![a-z0-9])", low):
                    return word
            elif word in name:
                return word
    return ""


def _guess_intent(user_text: str) -> str:
    """从用户原话里抽岗位方向。

    为什么要这个兜底
        多步规划时模型经常不给 search 步骤填 intent（实测那条复合请求就没有），
        空 intent 会让 direction_hits=0，进而让"改简历"被 has_results 跳过。
        用一个词表兜底比再调一次模型便宜得多，也确定得多。
    """
    text = user_text or ""
    for word in _INTENT_WORDS:
        if word in text:
            return word
    return ""


def _do_search(step: Step, plan: Plan, last_search: dict | None, user_text: str = "") -> dict:
    """执行 search 步骤。参数缺失时从上游结果补齐。"""
    intent = str(step.args.get("intent") or "").strip()
    cities = step.args.get("cities")
    salary = step.args.get("salary_min_daily")

    # 从上游 search 继承（用于"重新检索"这类场景）
    if last_search and not intent:
        intent = last_search.get("intent") or ""

    # 从用户原话里兜底抽方向（2026-12-15 实测发现）
    #   模型规划时经常不给 search 步骤填 intent —— 实测那条用户原话
    #   「先帮我查一下深圳有没有适合我的岗位…然后帮我修改简历」
    #   规划出的 search.args 里没有 intent，于是召回用了空方向：
    #   direction_hits=0 → 下游 tailor 的 run_if=has_results 判 false →
    #   改简历被跳过（而岗位明明有 2 个方向对口的）。
    #   这里从原话里抽一个方向词兜底，抽不到才留空。
    if not intent:
        intent = _guess_intent(user_text)
    if not intent:
        # 原话里没有方向词时（「有没有适合我的岗位」这种）从简历推 ——
        # 这是本项目的既有做法（匹配页也是按简历方向判的），不是新发明
        intent = _intent_from_resume()

    res = tools.search_jobs(
        intent=intent,
        cities=[str(c) for c in (cities or []) if str(c).strip()],
        salary_min_daily=int(salary) if salary else None,
    )
    # 把检索参数记进结果，供 discover 的"重新检索"复用
    if res["ok"]:
        res["data"]["intent"] = intent
        res["data"]["salary_min_daily"] = int(salary) if salary else None
    return res
