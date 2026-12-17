"""多步任务计划：预览 → 明确确认 → 通过后台任务队列执行 → 可查询结果。

设计原则
- 预览不产生副作用；确认接口要求显式 confirm=true。
- 幂等：支持 idempotency_key；执行前只允许 preview 状态入队。
- 可靠性：执行交给现有 task_queue（FOR UPDATE SKIP LOCKED、重试、取消、worker 崩溃恢复）。
- 边界：update_profile 等写步骤在预览中标记需要确认；所有执行都要求用户确认。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from ..db.pool import get_pool

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/agent/plans", tags=["agent-plans"])

_SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_plan (
    id BIGSERIAL PRIMARY KEY,
    message TEXT NOT NULL,
    goal TEXT,
    steps JSONB NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'preview'
        CHECK (status IN ('preview','approved','running','done','failed','cancelled')),
    result JSONB,
    error TEXT,
    task_id BIGINT,
    idempotency_key TEXT UNIQUE,
    attempts INT NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_agent_plan_status ON agent_plan (status, id DESC);
ALTER TABLE agent_plan ADD COLUMN IF NOT EXISTS attempts INT NOT NULL DEFAULT 0;
"""

_ALLOWED_TYPES = {"search", "discover", "tailor", "update_profile", "reply"}
_WRITE_TYPES = {"tailor", "update_profile"}


def _ensure(conn) -> None:
    try:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute(_SCHEMA)
        conn.execute("SET lock_timeout = 0")
        conn.commit()
    except Exception:
        conn.rollback()
        logger.warning("agent_plan schema 初始化跳过", exc_info=True)


class PlanReq(BaseModel):
    message: str = Field(min_length=2, max_length=500)
    idempotency_key: str | None = Field(default=None, max_length=120)


class ExecuteReq(BaseModel):
    confirm: bool = False


def _serialize(plan_id: int, row) -> dict:
    steps = row[2] or []
    return {
        "id": plan_id,
        "status": row[0],
        "goal": row[1] or "",
        "steps": row[2] or [],
        "result": row[3],
        "error": row[4],
        "task_id": row[5],
        "created_at": row[6].isoformat() if row[6] else None,
        "started_at": row[7].isoformat() if row[7] else None,
        "finished_at": row[8].isoformat() if row[8] else None,
        "retry_policy": "auto" if steps and all(s.get("risk") == "read" for s in steps) else "manual",
        "attempts": row[9] if len(row) > 9 else 0,
    }


@router.post("")
async def preview_plan(req: PlanReq) -> dict:
    text = (req.message or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="message 不能为空")
    from ..chat.planner import detect_multi_goal, make_plan

    with get_pool().connection() as conn:
        _ensure(conn)
        if req.idempotency_key:
            row = conn.execute(
                "SELECT id, status, goal, steps, result, error, task_id, created_at, started_at, finished_at "
                "FROM agent_plan WHERE idempotency_key=%s", (req.idempotency_key,)
            ).fetchone()
            if row:
                out = _serialize(row[0], row[1:])
                out["idempotent_replay"] = True
                return out
    if not detect_multi_goal(text):
        return {"needs_plan": False, "status": "not_multi", "steps": [],
                "note": "这是单目标请求，直接走对话即可；只有多目标/多步骤请求才需要计划确认。"}
    try:
        plan = await asyncio.wait_for(make_plan(text), timeout=25)
    except asyncio.TimeoutError as exc:
        logger.warning("多步计划生成超时：%s", text[:120])
        raise HTTPException(status_code=503, detail="规划服务暂时超时，请稍后重试") from exc
    except Exception as exc:  # noqa: BLE001
        logger.warning("多步计划生成失败：%s", exc)
        raise HTTPException(status_code=503, detail="规划服务暂时不可用，请稍后重试") from exc
    steps = []
    for s in (plan.steps or [])[:10]:
        if s.type not in _ALLOWED_TYPES:
            continue
        steps.append({
            "index": s.index, "type": s.type, "why": s.why or "",
            "args": s.args or {}, "run_if": s.run_if or "always",
            "depends_on": s.depends_on,
            "risk": "write" if s.type in _WRITE_TYPES else "read",
            "retryable": s.type not in _WRITE_TYPES,
            "needs_confirm": s.type in _WRITE_TYPES,
        })
    if not plan.steps or not steps:
        raise HTTPException(status_code=422, detail="没有生成可执行步骤，已拒绝创建空计划")
    requires = any(s["needs_confirm"] for s in steps)
    with get_pool().connection() as conn:
        _ensure(conn)
        try:
            row = conn.execute(
                """INSERT INTO agent_plan (message, goal, steps, status, idempotency_key)
                   VALUES (%s,%s,%s,'preview',%s)
                   RETURNING id, status, goal, steps, result, error, task_id, created_at, started_at, finished_at""",
                (text, plan.goal or "", json.dumps(steps, ensure_ascii=False), req.idempotency_key),
            ).fetchone()
            conn.commit()
        except Exception as exc:  # noqa: BLE001 - 幂等键并发冲突
            conn.rollback()
            if req.idempotency_key:
                row2 = conn.execute(
                    "SELECT id, status, goal, steps, result, error, task_id, created_at, started_at, finished_at "
                    "FROM agent_plan WHERE idempotency_key=%s", (req.idempotency_key,)
                ).fetchone()
                if row2:
                    out = _serialize(row2[0], row2[1:])
                    out["idempotent_replay"] = True
                    return out
            logger.exception("保存计划失败")
            raise HTTPException(status_code=500, detail="保存计划失败") from exc
    out = _serialize(row[0], row[1:])
    out["requires_confirm"] = requires
    out["needs_plan"] = True
    out["note"] = "这是预览，尚未执行任何动作；确认后请调用 /execute 并传 confirm=true。"
    return out


@router.get("/{plan_id}")
def get_plan(plan_id: int) -> dict:
    with get_pool().connection() as conn:
        _ensure(conn)
        row = conn.execute(
            "SELECT id, status, goal, steps, result, error, task_id, created_at, started_at, finished_at "
            "FROM agent_plan WHERE id=%s", (plan_id,)
        ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="计划不存在")
    return _serialize(row[0], row[1:])


@router.post("/{plan_id}/cancel")
def cancel_plan(plan_id: int) -> dict:
    with get_pool().connection() as conn:
        _ensure(conn)
        cur = conn.execute(
            "UPDATE agent_plan SET status='cancelled', finished_at=now(), updated_at=now() "
            "WHERE id=%s AND status='preview'", (plan_id,)
        )
        conn.commit()
    if cur.rowcount:
        return {"ok": True, "plan_id": plan_id, "status": "cancelled"}
    with get_pool().connection() as conn:
        row = conn.execute("SELECT status FROM agent_plan WHERE id=%s", (plan_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="计划不存在")
    raise HTTPException(status_code=409, detail=f"当前状态 {row[0]} 不可取消")


@router.post("/{plan_id}/execute")
def execute_plan(plan_id: int, req: ExecuteReq) -> dict:
    if not req.confirm:
        raise HTTPException(status_code=409, detail="请先查看计划，再明确传入 confirm=true 才会执行")
    from ..tasks import queue

    with get_pool().connection() as conn:
        _ensure(conn)
        row = conn.execute(
            "SELECT status, steps FROM agent_plan WHERE id=%s FOR UPDATE", (plan_id,)
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="计划不存在")
        status, steps = row[0], row[1] or []
        if status not in ("preview", "failed"):
            raise HTTPException(status_code=409, detail=f"当前状态 {status} 不可执行（只允许 preview 或 failed 人工重试）")
        if not steps:
            raise HTTPException(status_code=409, detail="计划没有可执行步骤")
        all_read = all(s.get("risk") == "read" for s in steps)
        try:
            task_id = queue.enqueue(conn, "agent_plan_execute", {"plan_id": plan_id},
                                    max_attempts=2 if all_read else 1)
            conn.execute(
                "UPDATE agent_plan SET status='approved', task_id=%s, error=NULL, started_at=NULL, "
                "finished_at=NULL, updated_at=now() WHERE id=%s",
                (task_id, plan_id),
            )
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            logger.exception("计划入队失败")
            raise HTTPException(status_code=500, detail="计划入队失败，请稍后重试") from exc
    return {"ok": True, "plan_id": plan_id, "task_id": task_id, "status": "approved",
            "retry_policy": "auto" if all_read else "manual",
            "max_attempts": 2 if all_read else 1,
            "note": "已入队，后台按计划执行；可通过 GET /api/agent/plans/{id} 查看状态与结果。"}
