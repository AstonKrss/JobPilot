"""Agent 面试准备与复盘：基于岗位 JD + 简历事实生成清单，并记录复盘。"""
from __future__ import annotations

import json
import logging
from datetime import datetime

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel

from ..db import match_repo
from ..db.pool import get_pool
from ..llm.deepseek import chat_json, parse_json_object

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/interview", tags=["interview"])

_SCHEMA = """
CREATE TABLE IF NOT EXISTS interview_prep (
    id BIGSERIAL PRIMARY KEY,
    resume_id BIGINT NOT NULL,
    job_id BIGINT NOT NULL,
    title TEXT,
    content JSONB NOT NULL DEFAULT '{}',
    source TEXT NOT NULL DEFAULT 'llm',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (resume_id, job_id)
);
CREATE TABLE IF NOT EXISTS interview_review (
    id BIGSERIAL PRIMARY KEY,
    job_id BIGINT,
    job_title TEXT,
    notes TEXT NOT NULL,
    summary JSONB NOT NULL DEFAULT '{}',
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def _ensure(conn) -> None:
    try:
        conn.execute("SET lock_timeout = '3s'")
        conn.execute(_SCHEMA)
        conn.execute("SET lock_timeout = 0")
        conn.commit()
    except Exception:
        conn.rollback()
        logger.warning("interview schema 初始化跳过", exc_info=True)


def _job(conn, job_id: int) -> dict:
    row = conn.execute(
        """SELECT j.id, p.title, p.company, p.city, p.must_have_skills, p.nice_to_have_skills,
                  p.description, j.raw_text
             FROM job j LEFT JOIN job_profile p ON p.job_id=j.id AND p.is_current
            WHERE j.id = %s""",
        (job_id,),
    ).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="岗位不存在")
    return {"id": row[0], "title": row[1] or f"岗位 #{job_id}", "company": row[2] or "",
            "city": row[3] or "", "must": list(row[4] or []), "nice": list(row[5] or []),
            "description": (row[6] or row[7] or "")[:4000]}


def _profile(conn, resume_id: int) -> dict:
    try:
        prof = match_repo.get_current_profile(conn, resume_id)
    except Exception:
        prof = None
    if not prof:
        raise HTTPException(status_code=404, detail="简历不存在或尚未解析")
    return prof


def _skills(prof: dict) -> list[str]:
    out = []
    for s in (prof or {}).get("skills") or []:
        name = s if isinstance(s, str) else (s.get("name") if isinstance(s, dict) else "")
        if str(name or "").strip():
            out.append(str(name).strip())
    return out


def _fallback_prep(job: dict, prof: dict) -> dict:
    rs = _skills(prof)
    must = [str(x) for x in job.get("must") or []]
    nice = [str(x) for x in job.get("nice") or []]
    low = " ".join(rs).lower()
    gaps = [s for s in must if s.lower() not in low] + [s for s in nice if s.lower() not in low]
    questions = []
    for s in (must + nice)[:5]:
        questions.append({"question": f"请结合项目说明你如何使用 {s}，遇到过什么问题？",
                          "type": "技术/项目", "evidence": f"简历技能：{s if s in rs else '未在简历中明确'}",
                          "gap": "" if s in rs else f"简历未直接体现 {s}，准备可迁移经验或学习计划"})
    if job.get("title"):
        questions.append({"question": f"为什么想投 {job['title']}？你觉得自己最匹配的一点是什么？",
                          "type": "动机/行为", "evidence": "用简历中的项目或课程经历回答", "gap": ""})
    if not questions:
        questions = [{"question": "请介绍一个你最有成就感的项目。", "type": "项目", "evidence": "简历项目经历", "gap": ""}]
    return {
        "summary": f"针对「{job.get('title')}」的准备清单（{job.get('company') or '公司未标'}）",
        "questions": questions[:8],
        "evidence": [f"简历技能：{'、'.join(rs[:8]) or '未识别'}"] +
                    ([f"岗位必备：{'、'.join(must[:8])}"] if must else []),
        "gaps": gaps[:8],
        "ask_back": ["团队目前最看重的能力是什么？", "这个岗位前 3 个月的主要目标是什么？",
                     "实习生/新人会有怎样的带教或上手路径？"],
    }


PREP_PROMPT = """你是面试教练。根据下列岗位与候选人简历事实，为候选人准备面试清单。
只输出 JSON：{"summary":"一句话说明","questions":[{"question":"题目","type":"技术/项目/行为/动机","evidence":"对应简历里的哪条事实，没有就写未体现","gap":"要补的点"}],"evidence":["关键匹配证据"],"gaps":["缺口或需准备的点"],"ask_back":["反问面试官的问题"]}
规则：题目必须针对岗位 JD 的真实要求；不得编造简历没有的项目/经历；缺口要如实写，不要用不存在的事实填空；questions 5-8 条。"""

REVIEW_PROMPT = """你是面试复盘助手。把候选人的面试复盘笔记整理成 JSON：
{"summary":"一句话总结","went_well":["做得好的点"],"improve":["需要改进的点"],"next_actions":["下一步可执行的准备动作"]}
只依据候选人给的笔记，不编造未提到的细节。"""


class PrepReq(BaseModel):
    resume_id: int
    job_id: int
    use_llm: bool = True


class ReviewReq(BaseModel):
    job_title: str | None = None
    job_id: int | None = None
    notes: str
    use_llm: bool = True


@router.get("/prep")
def get_prep(resume_id: int, job_id: int) -> dict:
    with get_pool().connection() as conn:
        _ensure(conn)
        row = conn.execute(
            "SELECT id, title, content, source, created_at FROM interview_prep WHERE resume_id=%s AND job_id=%s ORDER BY id DESC LIMIT 1",
            (resume_id, job_id),
        ).fetchone()
    if not row:
        return {"exists": False}
    return {"exists": True, "id": row[0], "resume_id": resume_id, "job_id": job_id,
            "title": row[1], "content": row[2] or {}, "source": row[3],
            "created_at": row[4].isoformat() if row[4] else None}


@router.post("/prep")
async def create_prep(req: PrepReq) -> dict:
    with get_pool().connection() as conn:
        _ensure(conn)
        job = _job(conn, req.job_id)
        prof = _profile(conn, req.resume_id)
    content, source = None, "fallback"
    if req.use_llm:
        try:
            user = json.dumps({"job": job, "resume": {"skills": _skills(prof), "basic": prof.get("basic"),
                                                       "projects": prof.get("projects")}}, ensure_ascii=False)[:6000]
            res = await chat_json(PREP_PROMPT, user, what="面试准备", max_tokens=1800)
            data = parse_json_object(res.text, what="面试准备")
            if isinstance(data, dict) and data.get("questions"):
                content = {
                    "summary": str(data.get("summary") or job["title"]),
                    "questions": data.get("questions")[:8],
                    "evidence": data.get("evidence") or [],
                    "gaps": data.get("gaps") or [],
                    "ask_back": data.get("ask_back") or [],
                }
                source = "llm"
        except Exception as exc:  # noqa: BLE001
            logger.info("面试准备 LLM 失败，使用规则兜底：%s", exc)
    if content is None:
        content = _fallback_prep(job, prof)
    with get_pool().connection() as conn:
        row = conn.execute(
            """INSERT INTO interview_prep (resume_id, job_id, title, content, source)
               VALUES (%s,%s,%s,%s,%s)
               ON CONFLICT (resume_id, job_id) DO UPDATE SET title=EXCLUDED.title,
                 content=EXCLUDED.content, source=EXCLUDED.source, created_at=now()
               RETURNING id, created_at""",
            (req.resume_id, req.job_id, job["title"], json.dumps(content, ensure_ascii=False), source),
        ).fetchone()
        conn.commit()
    return {"exists": True, "id": row[0], "resume_id": req.resume_id, "job_id": req.job_id,
            "title": job["title"], "content": content, "source": source,
            "created_at": row[1].isoformat() if row[1] else None}


def _fallback_review(notes: str) -> dict:
    lines = [l.strip(" -•\t") for l in (notes or "").splitlines() if l.strip()]
    if not lines:
        lines = [notes.strip()] if (notes or "").strip() else ["（没有记录具体内容）"]
    return {"summary": lines[0][:120], "went_well": lines[:2], "improve": lines[2:5] or lines[:2],
            "next_actions": [f"复盘并重答：{l[:60]}" for l in lines[:3]]}


@router.post("/review")
async def create_review(req: ReviewReq) -> dict:
    notes = (req.notes or "").strip()
    if not notes:
        raise HTTPException(status_code=422, detail="notes 不能为空")
    summary, source = None, "fallback"
    if req.use_llm:
        try:
            res = await chat_json(REVIEW_PROMPT, notes[:4000], what="面试复盘", max_tokens=1200)
            data = parse_json_object(res.text, what="面试复盘")
            if isinstance(data, dict) and data.get("summary"):
                summary = {"summary": str(data.get("summary")), "went_well": data.get("went_well") or [],
                           "improve": data.get("improve") or [], "next_actions": data.get("next_actions") or []}
                source = "llm"
        except Exception as exc:  # noqa: BLE001
            logger.info("面试复盘 LLM 失败，使用规则兜底：%s", exc)
    if summary is None:
        summary = _fallback_review(notes)
    with get_pool().connection() as conn:
        _ensure(conn)
        row = conn.execute(
            "INSERT INTO interview_review (job_id, job_title, notes, summary) VALUES (%s,%s,%s,%s) RETURNING id, created_at",
            (req.job_id, (req.job_title or "").strip() or None, notes[:6000], json.dumps(summary, ensure_ascii=False)),
        ).fetchone()
        conn.commit()
    return {"id": row[0], "job_id": req.job_id, "job_title": req.job_title, "notes": notes,
            "summary": summary, "source": source, "created_at": row[1].isoformat() if row[1] else None}


@router.get("/reviews")
def list_reviews(limit: int = Query(default=20, ge=1, le=100)) -> dict:
    with get_pool().connection() as conn:
        _ensure(conn)
        rows = conn.execute(
            "SELECT id, job_id, job_title, notes, summary, created_at FROM interview_review ORDER BY id DESC LIMIT %s",
            (limit,),
        ).fetchall()
    return {"count": len(rows), "items": [
        {"id": r[0], "job_id": r[1], "job_title": r[2], "notes": r[3], "summary": r[4] or {},
         "created_at": r[5].isoformat() if r[5] else None} for r in rows
    ]}


@router.get("/preps")
def list_preps(limit: int = Query(default=20, ge=1, le=100)) -> dict:
    with get_pool().connection() as conn:
        _ensure(conn)
        rows = conn.execute(
            "SELECT id, resume_id, job_id, title, source, created_at FROM interview_prep ORDER BY id DESC LIMIT %s",
            (limit,),
        ).fetchall()
    return {"count": len(rows), "items": [
        {"id": r[0], "resume_id": r[1], "job_id": r[2], "title": r[3], "source": r[4],
         "created_at": r[5].isoformat() if r[5] else None} for r in rows
    ]}
