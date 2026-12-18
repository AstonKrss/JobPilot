"""任务注册表：type → async handler(task, progress) -> result dict。

handler 约定
    async def handler(task: dict, progress) -> dict
    progress(text) 是异步回调：写 task_queue.progress 并做协作式取消检查
    （抛 TaskCancelled 时由 runner 落 cancelled 终态）。
    返回的 dict 会写进 task_queue.result。

parse_resume 的实现留在 api/resumes.py（它和上传/失败文案是同一上下文），
这里延迟 import —— 队列模块不该反向依赖 API 层的其余路由。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

ProgressFn = Callable[[str], Awaitable[None]]


async def _parse_resume_handler(task: dict, progress: ProgressFn) -> dict:
    """简历解析（含扫描件 OCR，1-2 分钟）。payload: {resume_id, path}"""
    from ..api.resumes import _parse_resume

    resume_id = int(task["payload"].get("resume_id") or 0)
    path = task["payload"].get("path") or ""
    if not resume_id or not path:
        raise ValueError(f"payload 缺少 resume_id/path：{task['payload']}")
    await progress(f"解析简历 #{resume_id}（{Path(path).suffix.lower()}）")
    # _parse_resume 自带完整的状态机（parsing→done/failed + 失败文案落库），
    # 这里只负责把它跑完并回填队列结果
    await _parse_resume(resume_id, Path(path))
    from ..db.pool import get_pool

    with get_pool().connection() as conn:
        row = conn.execute(
            "SELECT parse_status, parse_error FROM resume WHERE id = %s", (resume_id,)
        ).fetchone()
    status = row[0] if row else "unknown"
    if status == "failed":
        raise RuntimeError(row[1] or "解析失败（原因见 resume.parse_error）")
    return {"resume_id": resume_id, "parse_status": status}


async def _discover_run_handler(task: dict, progress: ProgressFn) -> dict:
    """主动发现一轮：去配置好的官网招聘页抓新岗位（可能 1-2 分钟）。"""
    from ..discover import agent as discover_agent

    async def notify(label: str) -> None:
        await progress(label)

    return await discover_agent.run_round(trigger="queue", notify=notify)


async def _match_rebuild_handler(task: dict, progress: ProgressFn) -> dict:
    """批量匹配重建：force 跳过缓存全量重算并预热缓存。payload: {resume_id}"""
    from ..api import match

    resume_id = int(task["payload"].get("resume_id") or 0)
    if not resume_id:
        raise ValueError(f"payload 缺少 resume_id：{task['payload']}")
    await progress(f"全量重算简历 #{resume_id} 的匹配（跳过缓存）…")
    started_label = "匹配重建（跳过缓存）"
    result = await match.list_matches(
        resume_id=resume_id,
        include_rejected=True,
        accept_relocation=False,
        accept_outsourcing=True,
        accept_internship=False,
        accept_parttime=False,
        target_cities="",
        force=True,
        job_id=None,
    )
    await progress(f"匹配完成：{result.get('counts') or {}}")
    return {
        "resume_id": resume_id,
        "total_jobs": result.get("total_jobs"),
        "counts": result.get("counts") or {},
        "cached": result.get("cached"),
        "label": started_label,
    }


async def _tailor_batch_handler(task: dict, progress: ProgressFn) -> dict:
    """批量定制简历。payload: {resume_id, job_ids: [...]}

    为什么做成后台任务而不是循环调单岗接口
        单岗定制约 40 秒。匹配页筛出 10 个"可以投"，串行点 10 次要等 7 分钟，
        而且中途切页就断了。放进队列后：可以离开、可以取消、进度可见。
        Postgres 队列（FOR UPDATE SKIP LOCKED）本来就在，不需要新依赖。

    每个岗位之间留 1 秒间隔：不是防招聘平台（我们只读），是防模型端点限流。

    单个岗位失败不中断整批 —— 求职者要的是"其余几个都成功"，
    而不是"第 3 个失败所以第 4-10 个也没做"。
    """
    import asyncio

    from ..rewrite.tailor import tailor_for_job

    resume_id = int(task["payload"].get("resume_id") or 0)
    job_ids = [int(j) for j in (task["payload"].get("job_ids") or []) if str(j).isdigit()]
    if not resume_id or not job_ids:
        raise ValueError(f"payload 缺少 resume_id/job_ids：{task['payload']}")

    done: list[dict] = []
    failed: list[dict] = []
    total = len(job_ids)

    for index, job_id in enumerate(job_ids, start=1):
        # progress() 内部做协作式取消检查：用户点取消会在这里抛 TaskCancelled，
        # runner 落 cancelled 终态，已完成的部分留在 result 里
        await progress(f"定制简历 {index}/{total}（岗位 #{job_id}）…")
        try:
            result = await tailor_for_job(resume_id, job_id)
        except Exception as exc:  # noqa: BLE001 - 单个失败不该中断整批
            logger.warning("批量定制：岗位 #%s 失败 %s", job_id, exc)
            failed.append({"job_id": job_id, "error": str(exc)[:200]})
        else:
            if result.get("error"):
                failed.append({"job_id": job_id, "error": str(result["error"])[:200]})
            else:
                done.append({
                    "job_id": job_id,
                    "job_title": result.get("job_title"),
                    "accepted": result.get("accepted"),
                    "rejected": len(result.get("rejected") or []),
                    "download_url": result.get("download_url"),
                })
        if index < total:
            await asyncio.sleep(1)

    await progress(f"完成 {len(done)}/{total}，失败 {len(failed)}")
    return {
        "resume_id": resume_id,
        "total": total,
        "done": done,
        "failed": failed,
    }


# type → handler。加新任务类型在这里登记；API 手动入队只放行 USER_ENQUEUEABLE 里的类型
async def _autopilot_cycle_handler(task: dict, progress: ProgressFn) -> dict:
    """Autopilot 一轮：规则匹配 → LLM 判断 → 生成话术 → 写打招呼队列。"""
    from ..autopilot import cycle

    result = await cycle.run_cycle(trigger=(task.get("payload") or {}).get("trigger", "queue"), notify=progress)
    result.pop("enrich", None)
    return result


async def _agent_run_handler(task: dict, progress: ProgressFn) -> dict:
    """阶段 2：后端编排的一整轮（搜索 → 判断 → 补全 → 打招呼 → HR）。"""
    from ..agent import runtime

    return await runtime.execute(trigger=(task.get("payload") or {}).get("trigger", "queue"), progress=progress)


async def _agent_plan_execute_handler(task: dict, progress: ProgressFn) -> dict:
    """执行已确认的多步计划：调用统一 ChatAgent 执行器并回写 agent_plan 状态。"""
    import psycopg
    from psycopg.types.json import Jsonb
    from ..db.pool import get_pool
    from ..chat.agent import handle_message

    payload = task.get("payload") or {}
    plan_id = int(payload.get("plan_id") or 0)
    if not plan_id:
        raise ValueError("payload 缺少 plan_id")
    with get_pool().connection() as conn:
        row = conn.execute("SELECT message, status FROM agent_plan WHERE id=%s", (plan_id,)).fetchone()
        if not row:
            raise ValueError(f"计划 #{plan_id} 不存在")
        message = row[0]
        conn.execute("UPDATE agent_plan SET status='running', attempts=attempts+1, started_at=now(), updated_at=now() WHERE id=%s", (plan_id,))
        conn.commit()
    try:
        result = await handle_message(message, None, progress)
        if isinstance(result, dict) and result.get("error"):
            raise RuntimeError(str(result["error"]))
        with get_pool().connection() as conn:
            conn.execute(
                "UPDATE agent_plan SET status='done', result=%s, error=NULL, finished_at=now(), updated_at=now() WHERE id=%s",
                (Jsonb(result), plan_id),
            )
            conn.commit()
        return {"plan_id": plan_id, "reply": result.get("reply") if isinstance(result, dict) else None,
                "result_keys": sorted(result.keys()) if isinstance(result, dict) else []}
    except Exception as exc:  # noqa: BLE001
        with get_pool().connection() as conn:
            conn.execute(
                "UPDATE agent_plan SET status='failed', error=%s, finished_at=now(), updated_at=now() WHERE id=%s",
                (str(exc)[:1000], plan_id),
            )
            conn.commit()
        raise


TASK_HANDLERS: dict[str, Callable[[dict, ProgressFn], Awaitable[dict]]] = {
    "agent_run": _agent_run_handler,
    "agent_plan_execute": _agent_plan_execute_handler,
    "autopilot_cycle": _autopilot_cycle_handler,
    "parse_resume": _parse_resume_handler,
    "discover_run": _discover_run_handler,
    "match_rebuild": _match_rebuild_handler,
    "tailor_batch": _tailor_batch_handler,
}

# 手动入队白名单：parse_resume 由上传/重解析流程自动入队，不开放手动塞
USER_ENQUEUEABLE = {"discover_run", "match_rebuild", "tailor_batch", "autopilot_cycle"}
