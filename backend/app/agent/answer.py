"""事实类问答：用真实数据回答，不凭感觉编（2026-12-16 阶段 3）。

背景（长对话实测，7 轮里有 3 轮错在这）
    第 4 轮「第二个还差什么，要不要改简历」→ 反问用户想按哪个改（明明刚认出 Devops）
    第 6 轮「推荐里有没有资深岗」        → 说"没有"，但没查数据，是凭感觉答的
    第 7 轮「总结设置、进度、下一步」      → 说"今天多打 10 个"（没改过），
                                            也没提"今天已经发了 10 个招呼"

    共同点：**答案本来就在库里（设置表 / 打招呼队列 / job_decision / 岗位表），
    却没去查，直接拼了一段文字**。

设计
    · 只处理「能确定答案」的问法。认不出来的返回 None，交给原 PlanAgent 对话。
    · **不调模型**：这些都是查表就能答的事实，调模型只会让它自由发挥。
    · 回答末尾带数据来源（"来自设置/队列"）——用户能自己核对。

覆盖
    1. 总结设置 / 今天进度 / 下一步
    2. 推荐里有没有资深岗
    3. 「第 N 个还差什么 / 要不要改简历」
    4. 「为什么没给 XX 投 / 为什么没打招呼」
"""

from __future__ import annotations

import logging
import re

from ..db.pool import get_pool

logger = logging.getLogger(__name__)

_SENIOR_WORDS = ("高级", "资深", "专家", "架构师", "负责人", "技术经理", "Senior", "senior", "Staff", "Principal")

# 中文/阿拉伯序号 → 1-based
_ORDINAL = {
    "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9, "十": 10,
}


def _ordinal_of(text: str) -> int | None:
    m = re.search(r"第\s*([一二两三四五六七八九十\d]+)\s*个", text or "")
    if not m:
        m = re.search(r"(?:前|后)\s*([一二两三四五六七八九十\d]+)\s*个", text or "")
    if not m:
        return None
    raw = m.group(1)
    if raw.isdigit():
        return int(raw)
    return _ORDINAL.get(raw)


def _last_job_ids(conn, conversation_id: int | None) -> list[int]:
    """最近一次带岗位卡片的助手回复里的 job_id（按顺序）。"""
    if not conversation_id:
        return []
    rows = conn.execute(
        """
        SELECT meta FROM conversation_message
         WHERE conversation_id = %s AND role = 'assistant' AND meta ? 'jobs'
         ORDER BY id DESC LIMIT 5
        """,
        (conversation_id,),
    ).fetchall()
    for (meta,) in rows:
        jobs = (meta or {}).get("jobs") or []
        ids = [int(j.get("job_id")) for j in jobs if j.get("job_id")]
        if ids:
            return ids
    return []


def _last_reco_message(conn, conversation_id: int | None) -> tuple[str, list[dict]]:
    """最近一条**带岗位推荐**的助手消息：(正文, meta.jobs)。

    为什么不是「最后一条助手消息」（2026-12-16 实测踩到）：
        用户问「第二个还差什么」时，最后一条助手消息可能是一句总结
        （"你的设置是…今天进度…"），里面没有岗位顺序。
        要以**带岗位卡片的那条**为准；「第 N 个」按它正文里出现的顺序数，
        那才是用户眼睛看到的顺序。
    """
    if not conversation_id:
        return "", []
    rows = conn.execute(
        "SELECT content, meta FROM conversation_message "
        "WHERE conversation_id = %s AND role = 'assistant' AND meta ? 'jobs' "
        "ORDER BY id DESC LIMIT 5",
        (conversation_id,),
    ).fetchall()
    for content, meta in rows:
        jobs = (meta or {}).get("jobs") or []
        if jobs:
            return (content or ""), jobs
    return "", []


def _ordinal_job(jobs: list[dict], text: str, n: int) -> dict | None:
    """按回复正文里的出现顺序取第 n 个岗位；正文没提全就退回卡片顺序。"""
    titles: dict[int, str] = {}
    for j in jobs:
        jid = j.get("job_id")
        t = (j.get("title") or "").strip()
        if jid is not None and t:
            titles[int(jid)] = t
    # 1) 正文里出现的顺序
    pos = []
    for jid, t in titles.items():
        i = text.find(t)
        if i >= 0:
            pos.append((i, jid))
    pos.sort()
    if len(pos) >= n:
        return jobs_by_id(jobs).get(pos[n - 1][1])
    # 2) 退回卡片顺序
    if 1 <= n <= len(jobs):
        return jobs[n - 1]
    return None


def jobs_by_id(jobs: list[dict]) -> dict[int, dict]:
    return {int(j["job_id"]): j for j in jobs if j.get("job_id") is not None}


def _job_row(conn, job_id: int) -> dict | None:
    # detail_level / url 在 job 表上，不在 job_profile（实测踩过：报 UndefinedColumn）
    row = conn.execute(
        "SELECT p.job_id, p.title, p.company, p.city, p.salary_raw, p.exp_min, "
        "p.must_have_skills, p.nice_to_have_skills, j.detail_level, j.url "
        "FROM job_profile p JOIN job j ON j.id = p.job_id "
        "WHERE p.job_id = %s AND p.is_current LIMIT 1",
        (int(job_id),),
    ).fetchone()
    if not row:
        return None
    return {
        "job_id": int(row[0]), "title": row[1], "company": row[2], "city": row[3],
        "salary_raw": row[4], "exp_min": row[5], "must_have_skills": row[6] or [],
        "nice_to_have_skills": row[7] or [], "detail_level": row[8], "url": row[9],
    }


# ---------------- 1. 总结设置 / 进度 ----------------

def _answer_status() -> dict:
    from ..autopilot import mission as mission_mod, settings as ap_settings, store
    from ..memory import profile_repo
    from . import state as bb

    with get_pool().connection() as conn:
        eff = ap_settings.effective(conn)
        sent = store.sent_today(conn)
        st = store.stats(conn)
        missions = mission_mod.list_missions(conn, active_only=True)
        mem = bb.active_memory(conn)
        boss = bb.health(conn, "boss")
        prof = profile_repo.get_flat_profile(conn)

    lines = ["**现在生效的设置**"]
    if prof.get("cities"):
        lines.append(f"- 目标城市：{'、'.join(prof['cities'])}")
    if prof.get("edu_level") or prof.get("work_auth"):
        lines.append(f"- 身份：{prof.get('edu_level', '')} {prof.get('work_auth', '')}".strip())
    if prof.get("salary_floor"):
        lines.append(f"- 薪资底线：{prof['salary_floor']}")
    cap = "不设上限（平台保护上限 %d）" % ap_settings.HARD_CAP if eff.get("daily_greet_unlimited") else eff["daily_greet"]
    lines.append(f"- 每天打招呼上限：{cap} 个" + ("（Autopilot 暂停中）" if not eff.get("enabled") else ""))
    if mem:
        for m in mem:
            scope = "今天" if m.get("scope") == "today" else "长期"
            lines.append(f"- 约束：{m.get('source_text') or m.get('kind')}（{scope}）")
    lines.append("")
    lines.append("**今天进度**")
    lines.append(f"- 已发 {sent}/{cap} 个招呼（队列里还有 {st.get('pending', 0) + st.get('review', 0)} 个待发）")
    if st.get("replied"):
        lines.append(f"- 已收到 {st['replied']} 个 HR 回复")
    if boss.get("cooling"):
        lines.append(f"- BOSS 风控冷却中（到 {boss['cooldown_until'][11:16]}）")
    if missions:
        lines.append("")
        lines.append("**进行中的任务**")
        for m in missions:
            lines.append(f"- {m['city']} {m['direction']}：{m['sent']}/{m['target']}（还差 {m['remaining']}）")
    lines.append("")
    lines.append("**下一步**")
    if not eff.get("enabled"):
        lines.append("- Autopilot 目前是暂停的，要跑的话说一句「开启自动投递」")
    elif missions:
        lines.append("- Autopilot 会按任务剩下的数量继续搜岗位、打招呼")
    else:
        lines.append("- 还没有投递任务。告诉我目标城市、方向、数量（例如：城市 + 方向 + 数量）就会开始")
    return {"reply": "\n".join(lines), "route": "answer_status"}


# ---------------- 2. 推荐里有没有资深岗 ----------------

def _answer_senior(conn, conversation_id: int | None, slots: dict) -> dict | None:
    ids = slots.get("last_job_ids") or _last_job_ids(conn, conversation_id)
    if not ids:
        return None
    rows = []
    for jid in ids[:6]:
        r = _job_row(conn, jid)
        if r:
            rows.append(r)
    senior = [r for r in rows if any(w in (r.get("title") or "") for w in _SENIOR_WORDS)]

    lines = [f"刚推荐的 {len(rows)} 个岗位里，查了标题和经验门槛："]
    lines.append("- " + "；".join(f"{r['title']}（{r.get('city') or '城市未标注'}，{r.get('exp_min') if r.get('exp_min') is not None else '不限'} 年）"
                                  for r in rows))
    if senior:
        lines.append(f"其中带「资深/高级」字样的是：{'、'.join(r['title'] for r in senior)}")
    else:
        lines.append("没有带「资深/高级/专家/负责人」字样的岗位。")
    return {"reply": "\n".join(lines), "route": "answer_senior"}


# ---------------- 3. 「第 N 个还差什么 / 要不要改简历」 ----------------

def _answer_gap(conn, conversation_id: int | None, slots: dict, user_text: str) -> dict | None:
    n = _ordinal_of(user_text)
    if not n:
        return None

    # 「第 N 个」以**最近一条带岗位卡片的回复**为准（用户眼睛看到的那个顺序）
    text, jobs = _last_reco_message(conn, conversation_id)
    hit_job = _ordinal_job(jobs, text, n)
    if not hit_job:
        return None
    job = _job_row(conn, int(hit_job["job_id"]))
    if not job:
        return None

    # 跑一次真实的匹配判定，拿缺口（不调模型：用规则层 + 语义判定缓存）
    from ..db import match_repo, repo
    from ..match.engine import Decision, rank
    from ..memory import profile_repo
    from ..chat.agent import _prefs_from_profile  # 复用同一套 prefs 装配口径

    rid = repo.get_default_resume_id(conn) or slots.get("resume_id")
    prof = profile_repo.get_flat_profile(conn)
    profile = match_repo.get_current_profile(conn, rid) if rid else None
    if not profile:
        return None

    prefs = _prefs_from_profile(prof, prof.get("cities") or [])
    results = rank(profile, [job], prefs, {})
    r = results[0] if results else None

    lines = [f"第 {n} 个是「{job['title']}」（{job.get('city') or '城市未标注'}）"]
    if r is None:
        return {"reply": "\n".join(lines) + "。它没有可用的匹配结论。", "route": "answer_gap"}

    if r.decision is Decision.REJECT:
        reasons = [c.detail for c in r.checks if c.decision.value == "reject"]
        lines.append("按现在的简历**投不进去**，卡在：" + "；".join(reasons[:3]))
    elif r.decision is Decision.PASS:
        lines.append(f"按现在的简历能投（参考分 {r.score}）。")
    else:
        lines.append(f"判定是「待确认」（参考分 {r.score if r.score is not None else '—'}），需要你核实。")

    missed = r.missed_skills or []
    if missed:
        lines.append(f"简历还差 {len(missed)} 项必备技能：" + "、".join(missed[:6]) + ("…" if len(missed) > 6 else ""))
    elif r.decision.value != "reject":
        lines.append("必备技能都覆盖了，简历不缺技能项。")

    for part in r.parts:
        if part.name == "经验年限" and part.score < part.max_score:
            lines.append(f"经验年限有差距：{part.detail}")

    hit = r.skill_hit_count
    must = r.skill_must_count
    if must:
        lines.append(f"必备技能命中 {hit}/{must}。")

    if missed:
        lines.append("要改简历的话，可以针对这几个缺项补：先把**你在别的项目里真实做过的**补进去，没有的就别硬写。")
    else:
        lines.append("要不要针对它改一份简历？说一句「按这个改简历」就行。")

    return {
        "reply": "\n".join(lines),
        "route": "answer_gap",
        "job": {"job_id": job["job_id"], "title": job["title"], "score": r.score,
                "missed_skills": missed, "decision": r.decision.value},
    }


# ---------------- 4. 「为什么没给 XX 投 / 没打招呼」 ----------------

def _answer_why(conn, user_text: str) -> dict | None:
    """用户问「为什么没投 XX」。查 job_decision + greet_queue，说真话。"""
    from . import state as bb

    m = re.search(r"(?:为什么|为啥|怎么).{0,6}(?:没|不).{0,6}(?:投|打|聊|沟通|联系)"
                  r"(?:给|跟|和|向)?\s*(.{1,16}?)(?:打|投|发|聊)?$", user_text or "")
    if not m:
        m = re.search(r"为什么.{0,4}没.{0,4}(?:打招呼|投递)", user_text or "")
    if not m or not m.groups():
        return None
    name = (m.group(1) or "").strip(" 「」\"'的岗职位工作")
    if not name or len(name) < 2:
        return None

    # 按标题模糊匹配最近的岗位
    rows = conn.execute(
        "SELECT jp.job_id, jp.title FROM job_profile jp WHERE jp.is_current AND jp.title ILIKE %s "
        "ORDER BY jp.job_id DESC LIMIT 3", (f"%{name}%",)
    ).fetchall()
    if not rows:
        return {"reply": f"我没在岗位库里找到标题含「{name}」的岗位——你是在哪看到的？把岗位名说全一点我再查。",
                "route": "answer_why"}
    job_id, title = rows[0]

    from ..db import repo
    rid = repo.get_default_resume_id(conn)
    d = bb.decision_of(conn, int(job_id), rid) if rid else None
    g = conn.execute(
        "SELECT status, error, reason FROM greet_queue WHERE job_id=%s ORDER BY id DESC LIMIT 1", (int(job_id),)
    ).fetchone()

    lines = [f"「{title}」"]
    if d:
        lines.append(f"- 判断结论：{d['verdict']}（{d['source']}）" + (f"，理由：{d['reason']}" if d.get("reason") else ""))
    else:
        lines.append("- 这个岗位还没有被 Autopilot 判断过（还没进过候选）。")
    if g:
        lines.append(f"- 打招呼状态：{g[0]}" + (f"（{g[1]}）" if g[1] else ""))
    else:
        lines.append("- 打招呼队列里没有这条记录。")
    return {"reply": "\n".join(lines), "route": "answer_why"}


def try_answer(user_text: str, *, conversation_id: int | None, slots: dict) -> dict | None:
    """识别并回答「查事实」类问题。认不出来返回 None。"""
    t = (user_text or "").strip()
    if not t:
        return None
    try:
        with get_pool().connection() as conn:
            # 1. 总结 / 设置 / 今天进度
            if re.search(r"总结|设置|进度|现状", t) and re.search(r"今天|现在|设置|进度|总结|下一步", t):
                return _answer_status()
            # 2. 资深岗
            if "资深" in t and re.search(r"推荐|有没有|刚才|这些", t):
                return _answer_senior(conn, conversation_id, slots)
            # 3. 第 N 个还差什么
            if _ordinal_of(t) and re.search(r"差什么|差哪|缺什么|要不要改|改简历|怎么样", t):
                return _answer_gap(conn, conversation_id, slots, t)
            # 4. 为什么没投 XX
            if re.search(r"为什么|为啥", t) and re.search(r"没|不", t) and re.search(r"投|打招呼|聊|沟通|联系", t):
                return _answer_why(conn, t)
    except Exception:  # noqa: BLE001 - 事实查询失败交回原对话链路
        logger.exception("事实问答失败，回退常规对话")
        return None
    return None
