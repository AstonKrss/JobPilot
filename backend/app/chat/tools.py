"""可复用的求职工具：检索、发现、定制简历、更新偏好。

为什么要单独抽这一层（用户实测提出）
    「先帮我查深圳有没有适合我的岗位…如果库里没有就调用主动发现…然后帮我
     修改简历…最后更新我的画像」

    这些动作原来全部内联在 `chat/agent.py` 的 handle_message 里，
    是一段 300 行的 if/else。多步规划器没法调用「其中一个动作」——
    它们不是一个函数，是散落在一个巨大分支里的代码块。

    抽成独立函数后：
      · 对话链路可以调（保持原有行为）
      · 多步执行器可以逐步调（新能力）
      · 测试可以直接调（不用起 HTTP）

设计约束
    每个工具的返回结构统一为 {"ok": bool, "data": ..., "note": str, "error": str|None}，
    因为执行器要按 ok 决定「继续 / 跳过下游 / 重规划」。返回裸 dict 会让
    执行器到处猜测"这次成功了吗"。
"""

from __future__ import annotations

import logging
from typing import Any

from ..db import match_repo, repo
from ..db.pool import get_pool
from ..memory import profile_repo, writer
from ..match.engine import Decision, rank

logger = logging.getLogger(__name__)


def _ok(data: Any = None, note: str = "") -> dict:
    return {"ok": True, "data": data, "note": note, "error": None}


def _fail(error: str, note: str = "") -> dict:
    return {"ok": False, "data": None, "note": note, "error": error}


def _pick_profile(profiles: dict[int, dict], default_rid: int | None) -> tuple[int | None, dict]:
    """挑一份简历。主简历优先，否则取 id 最大的（最新）。

    刻意不用语义选择：那会把测试样例简历选到真实简历前面（实测过）。
    """
    if not profiles:
        return None, {"reason": "库里没有已解析的简历"}
    if default_rid and default_rid in profiles:
        return default_rid, {"reason": "用你标记的主简历"}
    rid = max(profiles)
    return rid, {"reason": "用最新的一份简历"}


def _daily_to_monthly(daily: int) -> float:
    """把「一天 200」换算成月薪下限（用于和岗位薪资比较）。

    按 22 个工作日估：200 × 22 = 4400/月。这是**粗估**，
    只用于过滤明显低于用户预期的岗位，不做精确薪资计算 ——
    JD 里的薪资区间本身就不精确（很多写「面议」）。
    """
    return float(daily) * 22


def search_jobs(
    *,
    intent: str,
    cities: list[str] | None = None,
    salary_min_daily: int | None = None,
    limit: int = 6,
) -> dict:
    """检索岗位并跑四层判定。

    返回 data: {"jobs": [...], "blocked": [...], "job_count": int,
                "total": int, "resume_id": int|None, "filtered": {...}}

    job_count 是**能投的岗位数**（通过硬约束的），不是候选数 ——
    执行器的 run_if=empty_results 判断的是「有没有能投的」，
    用候选数会让「50 个候选但 0 个能投」被误判为"有结果"。
    """
    cities = [c for c in (cities or []) if c]
    try:
        with get_pool().connection() as conn:
            profiles = {int(r["resume_id"]): r for r in _all_profiles(conn)}
            jobs = match_repo.list_current_job_profiles(conn)
            default_rid = repo.get_default_resume_id(conn)
            prof = profile_repo.get_flat_profile(conn)

        resume_id, pick_note = _pick_profile(profiles, default_rid)
        if resume_id is None:
            return _fail("库里没有已解析的简历，先上传一份 PDF", pick_note["reason"])

        profile = profiles[resume_id]

        # 城市：本轮参数优先，否则用求职偏好
        effective_cities = cities or [
            str(c) for c in (prof.get("cities") or []) if str(c).strip()
        ]

        prefs = _prefs_from_profile(prof, effective_cities)

        # 召回：方向词 + 扩展词（不走模型，用词表；模型扩展太慢）
        from .tools_recall import recall_and_rank

        jobs_out, blocked_out, meta = recall_and_rank(
            intent=intent,
            profile=profile,
            jobs=jobs,
            prefs=prefs,
            limit=limit,
            salary_min_daily=salary_min_daily,
        )
        return _ok(
            {
                "jobs": jobs_out,
                "blocked": blocked_out,
                "job_count": len(jobs_out),
                # 方向真对上的数量。条件分支看这个，不看 job_count ——
                # 「有 1 个能投但方向不对」不等于"找到了"
                "direction_hits": meta.get("direction_hits", 0),
                "total": len(jobs),
                "candidate_count": meta.get("candidate_count", 0),
                "resume_id": resume_id,
                "filtered": meta.get("filtered") or {},
                "cities": effective_cities,
            },
            f"扫描 {len(jobs)} 个在库岗位，能投 {len(jobs_out)} 个"
            + (f"（{meta['filtered']}）" if meta.get("filtered") else ""),
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("检索失败")
        return _fail(f"检索失败：{exc}")


def _all_profiles(conn) -> list[dict]:
    rows = conn.execute(
        """
        SELECT r.id, r.file_name, p.basic, p.skills, p.experiences, p.projects
          FROM resume r
          LEFT JOIN resume_profile p ON p.resume_id = r.id AND p.is_current
         WHERE p.id IS NOT NULL
         ORDER BY r.id DESC
        """
    ).fetchall()
    return [
        {
            "resume_id": int(r[0]),
            "file_name": r[1],
            "basic": r[2] or {},
            "skills": r[3] or [],
            "experiences": r[4] or [],
            "projects": r[5] or [],
        }
        for r in rows
    ]


def _prefs_from_profile(prof: dict, cities: list[str] | None) -> dict:
    """从画像装配匹配偏好。与 chat/agent.py 的同名函数保持一致。"""
    nature = str(prof.get("job_nature") or "")
    outsourcing = prof.get("accept_outsourcing")
    if isinstance(outsourcing, str):
        outsourcing = outsourcing.strip().lower() in ("true", "1", "是", "接受", "可以")
    target = [str(c) for c in (cities or []) if str(c).strip()]
    if not target:
        target = [str(c) for c in (prof.get("cities") or []) if str(c).strip()]
    return {
        "accept_internship": nature in ("实习",) if nature else True,
        "accept_outsourcing": outsourcing if isinstance(outsourcing, bool) else True,
        "accept_parttime": "兼职" in nature,
        "target_cities": target,
    }


async def discover_jobs(*, cities: list[str] | None = None, notify=None) -> dict:
    """主动去官网抓新岗位并入库。"""
    try:
        from ..discover import agent as discover_agent

        summary = await discover_agent.run_round(trigger="chat-plan", notify=notify)
        new_jobs = summary.get("new_jobs") or []
        # 城市过滤：抓回来的岗位可能在其他城市
        if cities:
            wanted = set(cities)
            new_jobs = [
                j for j in new_jobs
                if not j.get("city") or j.get("city") in wanted
            ]
        return _ok(
            {
                "new_jobs": new_jobs,
                "new_count": len(new_jobs),
                "jobs_found": summary.get("jobs_found", 0),
                "jobs_new": summary.get("jobs_new", 0),
                "sources_total": summary.get("sources_total", 0),
                "failures": summary.get("failures") or [],
            },
            f"扫了 {summary.get('sources_total', 0)} 个来源，新增 {summary.get('jobs_new', 0)} 个岗位",
        )
    except RuntimeError as exc:
        # 上一轮还在跑：不当作失败，报告即可
        return _fail(str(exc), "上一轮发现还没结束")
    except Exception as exc:  # noqa: BLE001
        logger.exception("主动发现失败")
        return _fail(f"主动发现失败：{exc}")


async def tailor_resume(*, job_id: int | None = None, resume_id: int | None = None) -> dict:
    """按岗位定制简历。job_id 为空时用「最近一次检索的最优岗位」。"""
    try:
        if not job_id:
            return _fail("没有指定要投的岗位")
        if not resume_id:
            with get_pool().connection() as conn:
                resume_id = repo.get_default_resume_id(conn)
        if not resume_id:
            return _fail("找不到可用的简历")

        from ..rewrite.tailor import tailor_for_job

        result = await tailor_for_job(int(resume_id), int(job_id))
        if result.get("error"):
            return _fail(str(result["error"]))
        return _ok(
            {
                "job_id": job_id,
                "job_title": result.get("job_title"),
                "summary": result.get("summary"),
                "download_url": result.get("download_url"),
                "accepted": result.get("accepted"),
                "rejected": result.get("rejected") or [],
                "origin_kind": result.get("origin_kind"),
            },
            f"改好了「{result.get('job_title') or job_id}」的定制简历",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("定制简历失败")
        return _fail(f"定制简历失败：{exc}")


def update_profile(*, key: str, value: Any, modality: str = "additive") -> dict:
    """更新求职偏好槽位。"""
    try:
        from ..memory import extract

        if key not in extract.ALLOWED_KEYS:
            return _fail(f"未知的偏好槽位：{key}")
        if modality not in ("exclusive", "additive", "tentative"):
            modality = "additive"

        action = {
            "key": key,
            "op": "replace",
            "value": value,
            "modality": modality,
            "evidence": "用户在对话里提出的多步请求",
        }
        with get_pool().connection() as conn:
            written = writer.apply_actions(conn, [action])
            current = profile_repo.get_flat_profile(conn)
        applied = written.get("applied") or []
        if not applied:
            return _fail("偏好没有写入（可能被裁决为待确认）")
        note = writer.describe(applied)
        return _ok(
            {"applied": applied, "current": current.get(key)},
            f"已写入画像：{note}",
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("更新偏好失败")
        return _fail(f"更新偏好失败：{exc}")
