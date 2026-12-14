"""多步任务规划与执行：把复合请求拆成有序步骤，逐步执行，失败可重规划。

为什么必须有这一层（用户实测提出）
    「先帮我查深圳有没有适合我的岗位 工资要一天200以上 然后如果库里没有
     你就调用主动发现去搜索深圳的岗位 入库 然后帮我修改简历适合投他的简历
     去投 然后最后更新我的画像是求职加一个深圳地区」

    现有架构是「一次规划 → 选一个出口 → 执行 → 回复」。
    一个出口只能干一件事，所以这类请求会撞到 clarify，一件都没执行。
    实测：route=clarify，回复「想找什么方向的岗位？」。

和 ReAct 的区别
    ReAct 是「每步都想一次」，调用次数 = 步骤数 × 2，延迟线性叠加。
    这里是「一次规划出全部步骤 + 确定性执行 + 只在失败时重规划」，
    正常路径只需 2 次模型调用（规划 + 汇总），失败才 +1。

和 Orchestrator 的区别
    Orchestrator（之前的「一次规划定路由」）是**单目标**的。
    这一层是**多目标**的：它先判断「这句话要几件事」，再逐件执行。

步骤类型（封闭集合，不是自由文本）
    search       检索岗位（可带 salary_min / cities 约束）
    discover     主动去官网抓新岗位并入库
    tailor       按岗位定制简历
    update_profile  更新求职偏好槽位
    reply        汇总回复

为什么步骤类型要封闭
    让模型自由输出「第 3 步做什么」，它可能编出不存在的动作。
    封闭集合 + 参数 schema 校验，能保证「计划里的每一步都真的可执行」。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any

from ..llm.deepseek import chat_json, parse_json_object

logger = logging.getLogger(__name__)

# 允许的步骤类型。新增类型时必须同步在 executor 里实现，否则计划不可执行
STEP_TYPES = ("search", "discover", "tailor", "update_profile", "reply")

PLAN_SYSTEM = """你是求职助手的任务规划器。用户可能在一句话里提出**多件事**，你要拆成有序步骤。

只输出 JSON：
{
  "steps": [
    {"type": "search", "why": "为什么需要这一步", "args": {...},
     "run_if": "always | empty_results | has_results", "depends_on": null}
  ],
  "summary_goal": "整体目标一句话"
}

步骤类型只能是这 5 种：
1. search       检索岗位。args: {"intent": "方向", "cities": ["城市"], "salary_min_daily": 200}
2. discover     主动去官网抓新岗位。args: {"cities": ["城市"]}
3. tailor       按岗位定制简历。args: {"job_id": 数字 或 null 表示"最优的那个"}
4. update_profile  更新求职偏好。args: {"key": "槽位名", "value": 值, "modality": "exclusive|additive"}
5. reply        生成汇总回复。args: {}

run_if 控制条件执行：
- "always"       无条件执行（默认）
- "empty_results" 仅当上一步 search 没找到岗位时执行（用于「库里没有就去抓」）
- "has_results"  仅当上一步 search 找到岗位时执行

depends_on：填上一步的序号（从 1 开始），表示"要用那一步的结果"。null 表示不依赖。

规则：
- 用户只提一件事时，steps 只有 1-2 步（search 或 reply），不要凑数
- 用户提多件事时，按执行顺序拆，每件事一步
- 「如果没有就……」这类条件请求，用 run_if=empty_results 表达
- 「改简历去投」需要先 search 拿到 job_id，所以 tailor 的 depends_on 指向 search
- 最后一步通常是 reply；纯查询类请求可以省略（系统会自动补）
- 不要输出 plan/think 之类的额外字段

示例：用户说「查深圳后端岗，没有就去官网抓，然后改简历，最后记下深圳」
{"steps":[
  {"type":"search","why":"先查库里","args":{"intent":"后端","cities":["深圳"]},"run_if":"always"},
  {"type":"discover","why":"库里没有就主动抓","args":{"cities":["深圳"]},"run_if":"empty_results"},
  {"type":"tailor","why":"按最优岗位改简历","args":{"job_id":null},"run_if":"has_results","depends_on":1},
  {"type":"update_profile","why":"记住深圳","args":{"key":"cities","value":["深圳"],"modality":"additive"},"run_if":"always"},
  {"type":"reply","why":"汇总","args":{},"run_if":"always"}
]}"""


@dataclass(slots=True)
class Step:
    """一个执行步骤。"""

    index: int
    type: str
    why: str = ""
    args: dict = field(default_factory=dict)
    run_if: str = "always"
    depends_on: int | None = None
    # 运行时状态
    status: str = "pending"  # pending / running / done / skipped / failed
    detail: str = ""
    result: Any = None

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "type": self.type,
            "why": self.why,
            "args": self.args,
            "run_if": self.run_if,
            "status": self.status,
            "detail": self.detail,
        }


@dataclass(slots=True)
class Plan:
    steps: list[Step]
    goal: str = ""
    replans: int = 0

    def next_pending(self) -> Step | None:
        for s in self.steps:
            if s.status == "pending":
                return s
        return None

    def summary(self) -> dict:
        return {
            "goal": self.goal,
            "replans": self.replans,
            "steps": [s.to_dict() for s in self.steps],
        }


# 多目标信号：出现这些词说明用户在要求「不止一件事」。
#
# 为什么要先做规则预判再调模型
#   每条简单请求都多花一次规划调用，成本翻倍而收益为零。
#   规则命中的才走多步规划；没命中的走原来的单目标路径（已验证行为）。
#
# 判据是「动作词 + 连接词」同现，不是单个词：
#   「查一下有没有」只有动词，可能只是单次查询
#   「查一下…然后帮我改简历」是明确的复合请求
_MULTI_ACTION_MARKERS = (
    "然后", "接着", "之后", "再帮我", "顺便", "同时", "并且", "最后",
    "如果没", "如果没有", "如果没有就", "没有的话", "要是没有",
)

# 单个动作的就近表达（用于判断"至少两个动作"）
_ACTION_VERBS = {
    "search": ("查", "找", "搜", "看看", "有没有", "合适"),
    "discover": ("主动", "官网", "去抓", "抓取", "搜索新", "看看外面", "入库"),
    "tailor": ("改简历", "修改简历", "定制简历", "定制", "优化简历", "改一下简历"),
    "update_profile": ("记下", "记住", "更新", "加上", "保存到", "以后都"),
}


def detect_multi_goal(user_text: str) -> bool:
    """判断这句话是不是多目标请求。

    两条判据任一成立即算：
      1. 出现连接词（然后/接着/之后/最后…）
      2. 出现了 ≥2 类不同的动作动词
    """
    text = user_text or ""
    if any(m in text for m in _MULTI_ACTION_MARKERS):
        return True
    kinds = [
        kind for kind, verbs in _ACTION_VERBS.items()
        if any(v in text for v in verbs)
    ]
    return len(kinds) >= 2


def _clean_steps(raw: list) -> list[Step]:
    """校验并规整模型输出的步骤列表。

    非法步骤（未知类型 / 缺 args）直接丢弃而不是抛错 ——
    少做一件事比整个请求失败好，且失败原因会出现在 plan 里。

    depends_on 必须跟着重新编号（2026-12-14 修）
        模型输出 [search, {bogus}, tailor(dep=2), reply] 时，丢弃 bogus 后
        tailor 被重排成 index=2，但 depends_on 还是 2 —— 指向自己。
        should_run 于是读到 (pending, result=None) → 判定"没有方向命中" →
        改简历静默跳过。模型偶尔吐非法步骤是常态，这条必须处理。
    """
    steps: list[Step] = []
    remap: dict[int, int] = {}          # 旧序号 → 新序号
    pending_deps: list[tuple[int, int]] = []   # (新序号, 旧 depends_on)

    for old_index, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            continue
        stype = str(item.get("type") or "").strip().lower()
        if stype not in STEP_TYPES:
            logger.debug("跳过未知步骤类型：%s", stype)
            continue
        args = item.get("args")
        if not isinstance(args, dict):
            args = {}
        run_if = str(item.get("run_if") or "always").strip().lower()
        if run_if not in ("always", "empty_results", "has_results"):
            run_if = "always"
        dep = item.get("depends_on")
        dep_idx = int(dep) if isinstance(dep, int) and dep > 0 else None

        new_index = len(steps) + 1
        remap[old_index] = new_index
        steps.append(
            Step(
                index=new_index,
                type=stype,
                why=str(item.get("why") or "")[:120],
                args=args,
                run_if=run_if,
                depends_on=dep_idx,
            )
        )
        if dep_idx is not None:
            pending_deps.append((new_index, dep_idx))

    # 二次遍历：depends_on 从旧序号映射到新序号。
    # 映射不到（依赖步骤被丢弃）或指向自己/后面 → 置 None，
    # should_run 会回退到"最近一次已执行的 search"。
    by_index = {s.index: s for s in steps}
    for new_index, old_dep in pending_deps:
        step = by_index[new_index]
        mapped = remap.get(old_dep)
        if mapped is not None and mapped < new_index:
            step.depends_on = mapped
        else:
            logger.debug("步骤 %s 的依赖 %s 无法映射，置空", new_index, old_dep)
            step.depends_on = None
    return steps


async def make_plan(user_text: str, context: str = "") -> Plan:
    """让模型把用户请求拆成步骤。

    规划失败时返回一个保守的单步计划（search），
    而不是空计划 —— 空计划等于什么都不做，用户会以为系统坏了。
    """
    try:
        result = await chat_json(
            PLAN_SYSTEM,
            (f"{context}\n\n" if context else "") + f"用户说：{user_text}",
            what="任务规划",
            max_tokens=1200,
            cache_tag=None,
        )
        data = parse_json_object(result.text, what="任务规划")
        steps = _clean_steps(data.get("steps") or [])
    except Exception as exc:  # noqa: BLE001 - 规划失败要有兜底
        logger.warning("任务规划失败，退回单步检索：%s", exc)
        return Plan(
            steps=[
                Step(index=1, type="search", why="规划失败，按最可能的意图检索",
                     args={"intent": "", "cities": []}),
            ],
            goal=user_text[:60],
        )

    if not steps:
        steps = [Step(index=1, type="search", why="模型没给出步骤，按检索处理",
                      args={"intent": "", "cities": []})]

    # 自动补 reply：模型经常忘，但用户必须拿到一句总结
    if steps[-1].type != "reply":
        steps.append(
            Step(index=len(steps) + 1, type="reply", why="汇总结果", args={})
        )

    # 重排 index（丢弃非法步骤后可能不连续）
    for i, s in enumerate(steps, start=1):
        s.index = i

    return Plan(steps=steps, goal=str(data.get("summary_goal") or user_text[:60]))


def should_run(step: Step, plan: Plan) -> tuple[bool, str]:
    """按 run_if 判断这一步该不该跑。返回 (是否执行, 原因)。"""
    if step.run_if == "always":
        return True, ""

    # 找它依赖的那一步（或前一个 search）
    ref: Step | None = None
    if step.depends_on:
        ref = next((s for s in plan.steps if s.index == step.depends_on), None)
    if ref is None:
        # 没显式依赖时，看**最近一次已执行的 search**
        for s in reversed(plan.steps[: step.index - 1]):
            if s.type == "search" and s.status == "done":
                ref = s
                break

    if ref is None:
        # 没有可参照的 search：条件无法判断，保守跳过
        return False, "没有可参照的检索结果，条件不成立"

    # 条件看的是**方向对上的数量**，不是"能投的数量"。
    # 实测踩到：用户问「成都量子计算岗」，库里只有 1 个能投的
    # AI 产品经理岗（方向完全不对），却因此跳过了"没有就去官网抓"。
    # 「有能投的」和「找到了用户要的」是两件事。
    hits = (ref.result or {}).get("direction_hits")
    if hits is None:
        hits = (ref.result or {}).get("job_count", 0)
    found = bool(hits)
    if step.run_if == "empty_results":
        return (not found), (
            "" if not found else f"检索已找到 {hits} 个方向对口的岗位，无需主动抓取"
        )
    if step.run_if == "has_results":
        return found, ("" if found else "检索没有方向对口的岗位，跳过")

    return True, ""


def replan_after_failure(plan: Plan, failed: Step, reason: str) -> Plan | None:
    """某一步失败后的重规划。

    这里刻意**不调模型**：失败原因通常是确定的（超时、来源为空、没有岗位），
    对应处置也是确定的（跳过 / 换下一个岗位 / 继续）。让模型重规划只会
    多一次调用、多一层不确定。

    真正需要模型重规划的场景（用户改了目标、发现的结果完全不符合预期）
    目前没有数据支撑，先不做 —— 留着接口，等有真实案例再填。
    """
    plan.replans += 1

    if failed.type == "discover":
        # 抓取失败：不影响后续（改简历/更新画像仍可基于库里现有岗位）
        failed.status = "failed"
        failed.detail = f"{reason}（继续执行后续步骤）"
        return plan

    if failed.type == "search":
        # 检索失败：后续依赖检索的步骤必须跳过
        failed.status = "failed"
        failed.detail = reason
        for s in plan.steps:
            if s.status == "pending" and (s.depends_on == failed.index or
                                          s.run_if in ("has_results", "empty_results")):
                s.status = "skipped"
                s.detail = "上游检索失败"
        return plan

    if failed.type == "tailor":
        # 改简历失败：只跳过它，后续（回复）继续
        failed.status = "failed"
        failed.detail = reason
        return plan

    failed.status = "failed"
    failed.detail = reason
    return plan
