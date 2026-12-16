"""Agent 统一工具表（阶段 1）。

一处注册，对话、Autopilot、以后的 Runtime 都从这里调。阶段 1 只把已有函数包一层，
不改它们的逻辑；阶段 2 再把浏览器动作接进来（kind="browser"，走 action 队列）。

    @tool("query_settings", risk="read")
    async def query_settings(**_): ...

每个工具统一返回 {"ok": bool, "data": Any, "observation": str, "error": str|None}
—— observation 是给规划器/对话看的一句人话。
"""

from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)


@dataclass
class Tool:
    name: str
    fn: Callable[..., Awaitable[dict]]
    kind: str = "backend"        # backend | browser
    risk: str = "read"           # read | write | irreversible
    needs_user: bool = False     # True：执行前必须 ask_user（HR 要简历/电话/微信/面试）
    doc: str = ""


REGISTRY: dict[str, Tool] = {}


def tool(name: str, *, kind: str = "backend", risk: str = "read", needs_user: bool = False):
    def deco(fn):
        REGISTRY[name] = Tool(name, fn, kind, risk, needs_user, (inspect.getdoc(fn) or "").split("\n")[0])
        return fn
    return deco


def ok(data: Any = None, observation: str = "") -> dict:
    return {"ok": True, "data": data, "observation": observation, "error": None}


def fail(error: str, observation: str = "") -> dict:
    return {"ok": False, "data": None, "observation": observation or error, "error": error}


async def call(name: str, **args) -> dict:
    t = REGISTRY.get(name)
    if t is None:
        return fail(f"未知工具：{name}")
    if t.needs_user and not args.pop("_user_approved", False):
        return fail("needs_user", f"{name} 需要你确认后才能执行")
    try:
        return await t.fn(**args)
    except Exception as exc:  # noqa: BLE001 - 工具失败不让调用方崩
        logger.exception("工具 %s 失败", name)
        return fail(f"{type(exc).__name__}: {exc}")


def describe() -> list[dict]:
    return [{"name": t.name, "kind": t.kind, "risk": t.risk, "needs_user": t.needs_user, "doc": t.doc}
            for t in REGISTRY.values()]


# ---------------- 后端工具（包装已有函数） ----------------

@tool("autopilot_status")
async def autopilot_status(**_) -> dict:
    """今日额度、任务进度、平台健康度、生效中的约束。"""
    from ..db.pool import get_pool
    from ..autopilot import mission as mission_mod, settings as ap_settings, store
    from . import state
    with get_pool().connection() as conn:
        eff = ap_settings.effective(conn)
        sent = store.sent_today(conn)
        ms = mission_mod.list_missions(conn, active_only=True)
        boss = state.health(conn, "boss")
        mem = state.active_memory(conn)
    obs = f"今日已发 {sent}/{eff['daily_greet']}；进行中任务 {len(ms)} 个" + ("；BOSS 冷却中" if boss["cooling"] else "")
    return ok({"sent": sent, "cap": eff["daily_greet"], "enabled": eff.get("enabled"), "missions": ms,
               "boss": boss, "constraints": mem}, obs)


@tool("set_setting", risk="write")
async def set_setting(text: str = "", scope: str | None = None, changes: dict | None = None, **_) -> dict:
    """改 Autopilot 设置（今天/长期）。可传原话 text 或结构化 changes。"""
    from ..db.pool import get_pool
    from ..autopilot import settings as ap_settings
    intent = ap_settings.parse_setting_intent(text) if text else {"scope": scope or "today", "changes": changes or {}}
    if not intent:
        return fail("没识别出要改什么设置")
    with get_pool().connection() as conn:
        res = ap_settings.apply_intent(conn, intent, note=text or "agent")
    return ok(res, res["message"])


@tool("add_constraint", risk="write")
async def add_constraint(text: str, **_) -> dict:
    """记一条约束（不投外包 / 排除某公司 / 只投某城市…），默认长期，说「今天」只管今天。"""
    from ..db.pool import get_pool
    from . import state
    c = state.parse_constraint(text)
    if not c:
        return fail("没识别出约束")
    with get_pool().connection() as conn:
        msg = state.apply_constraint(conn, c, text)
    return ok(c, msg)


@tool("why_job")
async def why_job(job_id: int, resume_id: int | None = None, **_) -> dict:
    """查某个岗位为什么投 / 没投（读 job_decision 和打招呼队列，不现编）。"""
    from ..db.pool import get_pool
    from ..db import repo
    from . import state
    with get_pool().connection() as conn:
        rid = resume_id or repo.get_default_resume_id(conn)
        d = state.decision_of(conn, int(job_id), rid)
        g = conn.execute("SELECT status, error, done_at FROM greet_queue WHERE job_id=%s ORDER BY id DESC LIMIT 1",
                         (int(job_id),)).fetchone()
    if not d and not g:
        return ok(None, "这个岗位 Autopilot 还没判断过")
    parts = []
    if d:
        parts.append(f"判断结论：{d['verdict']}（{d['source']}）{d.get('reason') or ''}")
    if g:
        parts.append(f"打招呼状态：{g[0]}" + (f"，{g[1]}" if g[1] else ""))
    return ok({"decision": d, "greet": g and {"status": g[0], "error": g[1]}}, "；".join(parts))


@tool("run_autopilot", risk="write")
async def run_autopilot(**_) -> dict:
    """让扩展立即跑一轮（正在跑或平台冷却中会拒绝）。"""
    from ..db.pool import get_pool
    from ..autopilot import store
    from . import state
    with get_pool().connection() as conn:
        ext = store.ext_status(conn) or {}
        h = state.health(conn, "boss")
        if ext.get("running"):
            return fail("busy", "扩展正在跑一轮，结束后再触发")
        if h["cooling"]:
            return fail("cooling", f"BOSS 风控冷却中，到 {h['cooldown_until'][11:16]} 后再搜；可以先用库存岗位")
        store.request_run(conn)
    return ok(None, "已通知扩展立即跑一轮")


@tool("discover_official", risk="write")
async def discover_official(**_) -> dict:
    """去已录入的公司官网招聘页找新岗位（后台任务，异步）。"""
    from ..db.pool import get_pool
    from ..tasks import queue
    with get_pool().connection() as conn:
        busy = conn.execute("SELECT 1 FROM task_queue WHERE type='discover_run' AND status IN ('pending','running') LIMIT 1").fetchone()
        if busy:
            return fail("busy", "官网发现已经在跑")
        queue.enqueue(conn, "discover_run", {"trigger": "agent"})
    return ok(None, "已开始一轮官网发现")


# 浏览器工具（阶段 2 接 action 队列）先登记名字，便于规划器知道有哪些能力
for _n, _risk, _nu in [("boss_search", "read", False), ("boss_job_detail", "read", False),
                       ("boss_greet", "irreversible", False), ("boss_sync_chats", "read", False),
                       ("boss_reply_hr", "irreversible", True)]:
    async def _pending(**_a):
        return fail("not_ready", "浏览器动作在阶段 2 接入，目前由扩展的自动流程执行")
    REGISTRY[_n] = Tool(_n, _pending, "browser", _risk, _nu, "阶段 2 接入")
