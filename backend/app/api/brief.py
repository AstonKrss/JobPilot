"""每日简报：汇总 HR 待确认、投递跟进、进行中任务、新岗位与下一步建议。"""
from __future__ import annotations

import logging
from datetime import datetime

from fastapi import APIRouter
from fastapi import APIRouter as _APIRouter

from ..db.pool import get_pool
from ..autopilot import mission as mission_mod, store, suggest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/brief", tags=["brief"])


@router.get("/today")
def today() -> dict:
    hr_items, followups, missions, new_jobs = [], [], [], []
    new_count = 0
    with get_pool().connection() as conn:
        try:
            store.ensure_schema(conn)
            mission_mod.ensure_schema(conn)
        except Exception:
            logger.debug("brief schema 检查失败（继续）", exc_info=True)
        try:
            rows = conn.execute(
                """SELECT a.id, a.job_id, a.job_title, a.kind, a.hr_text, a.created_at
                     FROM hr_action a WHERE a.status='review' ORDER BY a.id DESC LIMIT 5"""
            ).fetchall()
            hr_items = [{"id": r[0], "job_id": r[1], "job_title": r[2],
                         "kind_label": store.HR_KINDS.get(r[3], ("其他",))[0],
                         "hr_text": (r[4] or "")[:160],
                         "created_at": r[5].isoformat() if r[5] else None} for r in rows]
        except Exception:
            logger.debug("brief hr_actions 查询失败", exc_info=True)
        try:
            rows = conn.execute(
                """SELECT a.id, p.title, p.company, a.updated_at
                     FROM application a JOIN job j ON j.id=a.job_id
                     LEFT JOIN job_profile p ON p.job_id=a.job_id AND p.is_current
                    WHERE a.status='applied' AND a.updated_at < now() - interval '7 days'
                      AND NOT EXISTS (
                        SELECT 1 FROM chat_log c
                         WHERE c.job_id=a.job_id AND c.role='HR' AND c.synced_at > a.updated_at)
                    ORDER BY a.updated_at ASC LIMIT 5"""
            ).fetchall()
            followups = [{"id": r[0], "title": r[1] or f"岗位 #{r[0]}", "company": r[2] or "",
                          "updated_at": r[3].isoformat() if r[3] else None} for r in rows]
        except Exception:
            logger.debug("brief followup 查询失败", exc_info=True)
        try:
            missions = [
                {"id": m["id"], "city": m["city"], "direction": m["direction"],
                 "target": m["target"], "sent": m["sent"], "remaining": m["remaining"]}
                for m in mission_mod.list_missions(conn, active_only=True)[:5]
            ]
        except Exception:
            logger.debug("brief missions 查询失败", exc_info=True)
        try:
            new_count = int(conn.execute(
                "SELECT count(*) FROM job WHERE created_at > now() - interval '7 days'"
            ).fetchone()[0] or 0)
            rows = conn.execute(
                """SELECT j.id, p.title, p.city, j.created_at
                     FROM job j LEFT JOIN job_profile p ON p.job_id=j.id AND p.is_current
                    WHERE j.created_at > now() - interval '7 days'
                    ORDER BY j.id DESC LIMIT 3"""
            ).fetchall()
            new_jobs = [{"job_id": r[0], "title": r[1] or f"岗位 #{r[0]}", "city": r[2] or "",
                         "created_at": r[3].isoformat() if r[3] else None} for r in rows]
        except Exception:
            logger.debug("brief new jobs 查询失败", exc_info=True)
        try:
            suggestion = suggest.build(conn)
        except Exception:
            suggestion = {}
    parts = []
    if hr_items:
        parts.append(f"{len(hr_items)} 条 HR 回复/请求等你确认")
    if missions:
        parts.append(f"{len(missions)} 个进行中的投递任务")
    if followups:
        parts.append(f"{len(followups)} 个投递超过 7 天没有新回复")
    if new_count:
        parts.append(f"近 7 天新增 {new_count} 个岗位")
    if suggestion.get("text"):
        parts.append(f"建议下一步：{suggestion['text']}")
    text = "今日简报：" + ("；".join(parts) if parts else "目前没有待处理事项，可以继续按画像找岗位。")
    return {
        "date": datetime.now().strftime("%Y-%m-%d"),
        "text": text,
        "hr_pending": {"count": len(hr_items), "items": hr_items},
        "followups": {"count": len(followups), "items": followups},
        "missions": {"count": len(missions), "items": missions},
        "new_jobs": {"count": new_count, "items": new_jobs},
        "suggestion": suggestion,
    }
