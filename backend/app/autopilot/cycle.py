"""Autopilot 一轮循环。

两条触发路径，汇合到同一个 run_cycle：
    1. 后端 worker 按 goal.interval_min 定时入队 autopilot_cycle
    2. 扩展抓完一批新岗位后调 POST /api/autopilot/cycle 立即跑一轮

一轮做什么（全部自动，不需要用户点）
    1 计划   按简历 + 目标算出搜索词和城市（给扩展的搜索任务）
    2 候选   规则匹配全库（硬约束否决），排除已打过招呼/已有沟通的岗位
    3 闸门   资历闸门（学生投"高级/3年以上"）、标题排除词、公司排除
    4 判断   LLM 对剩下的 Top N 打 fit、写话术（带缓存）
    5 校验   话术事实校验，不过就用保底话术
    6 入队   按 fit 排序，按每日剩余额度写进 greet_queue
    7 补全   候选里只有摘要的岗位，生成"去详情页补抓"清单给扩展

为什么话术校验不过不直接丢岗位
    岗位本身是好岗位，只是模型话术写坏了。保底话术虽然朴素，但事实完全来自简历。
"""

from __future__ import annotations

import logging
import time

from ..db import match_repo, repo
from ..db.pool import get_pool
from ..match.engine import rank
from . import decide, mission as mission_mod, settings as ap_settings, store

logger = logging.getLogger(__name__)

# 每轮最多交给模型判断的岗位数：控制单轮成本（约 LLM_MAX/5 次调用）
LLM_MAX = 25

# 简历技能 → BOSS 搜索词。与 radar.SKILL_TO_QUERY 同义，但这里要的是"能直接搜出岗位的词"
_DIRECTION = {
    "java": "Java", "spring": "Java", "spring boot": "Java", "springboot": "Java",
    "python": "Python", "django": "Python", "flask": "Python", "fastapi": "Python",
    "go": "Golang", "golang": "Golang",
    "c++": "C++", "vue": "前端", "react": "前端", "javascript": "前端", "typescript": "前端",
    "llm": "AI应用开发", "agent": "AI应用开发", "rag": "AI应用开发", "langchain": "AI应用开发",
    "大模型": "AI应用开发", "prompt": "AI应用开发",
    "测试": "测试开发", "自动化测试": "测试开发",
}


def plan_keywords(profile: dict, goal: dict) -> list[str]:
    """搜索词。用户写了就用用户的；没写按简历推：方向词 × 岗位叫法，最多 goal.max_keywords 个。

    为什么要多：BOSS 每个词只给几十条结果，而同一类岗位的叫法很分散
    （"Java实习""后端实习生""软件开发实习""开发工程师 实习""大模型应用 实习"……），
    只搜 3-4 个词，一轮最多抓到一两百条，过完硬约束剩十几个。
    """
    limit = max(1, min(int(goal.get("max_keywords") or 8), 16))
    user_kw = [str(k).strip() for k in (goal.get("keywords") or []) if str(k).strip()]
    if user_kw:
        return user_kw[:limit]
    dirs: list[str] = []
    for s in profile.get("skills") or []:
        name = (s if isinstance(s, str) else (s.get("name") or "")).strip().lower()
        d = _DIRECTION.get(name)
        if d and d not in dirs:
            dirs.append(d)
    blob = str(profile.get("projects") or "").lower()
    if any(w in blob for w in ("agent", "llm", "大模型", "rag")) and "AI应用开发" not in dirs:
        dirs.insert(0, "AI应用开发")
    if not dirs:
        dirs = ["后端开发"]
    student = goal.get("accept_internship", True) and _is_student(profile)
    suffix = " 实习" if student else ""
    out: list[str] = [f"{d}{suffix}" for d in dirs[:4]]
    # 同方向的其他常见叫法
    extra = ["后端开发", "软件开发", "大模型应用", "Agent开发", "全栈开发", "测试开发", "开发工程师"]
    if "Java" in dirs:
        extra.insert(0, "Java后端")
    if "Python" in dirs:
        extra.insert(1, "Python开发")
    for e in extra:
        if len(out) >= limit:
            break
        kw = f"{e}{suffix}"
        if kw not in out:
            out.append(kw)
    if student and len(out) < limit:
        out.append("2028届 实习" if (profile.get("basic") or {}).get("graduation_year") == 2028 else "软件 实习生")
    return out[:limit]


def _is_student(profile: dict) -> bool:
    basic = profile.get("basic") or {}
    years = basic.get("work_years")
    return years is None or float(years or 0) < 1


def plan_cities(conn, goal: dict) -> list[str]:
    cities = [str(c).strip() for c in (goal.get("cities") or []) if str(c).strip()]
    if cities:
        return cities
    try:
        from ..memory import profile_repo

        flat = profile_repo.get_flat_profile(conn)
        raw = flat.get("cities")
        if isinstance(raw, list):
            cities = [str(c).strip() for c in raw if str(c).strip()]
        elif isinstance(raw, str) and raw.strip():
            cities = [raw.strip()]
    except Exception:  # noqa: BLE001
        logger.debug("读求职偏好城市失败", exc_info=True)
    return cities


def _city_ok(job_city: str | None, cities: list[str]) -> bool:
    if not cities:
        return True
    if not job_city:
        return True  # 城市未知不卡（硬约束层已有完整判断）
    return any(c in job_city or job_city in c for c in cities)


def build_search_tasks(keywords: list[str], cities: list[str]) -> list[dict]:
    from ..discover.platform_urls import boss_search_url

    tasks = []
    for city in cities or ["广州"]:
        for kw in keywords:
            url = boss_search_url(city, kw)
            if url:
                tasks.append({"platform": "boss", "city": city, "keyword": kw, "url": url})
    return tasks


async def run_cycle(trigger: str = "manual", notify=None, dry_run: bool = False) -> dict:
    """跑一轮。返回摘要（同时写进 autopilot_run）。

    dry_run=True：照常判断、生成话术，但不写打招呼队列 —— 用来看"它会给谁打招呼、说什么"。
    """
    t0 = time.monotonic()

    async def say(text: str) -> None:
        logger.info("[autopilot] %s", text)
        try:
            from . import live
            with get_pool().connection() as _c:
                live.add(_c, text, stage="判断岗位")
        except Exception:  # noqa: BLE001
            pass
        if notify:
            try:
                await notify(text)
            except Exception:  # noqa: BLE001
                pass

    with get_pool().connection() as conn:
        store.ensure_schema(conn)
        goal = ap_settings.effective(conn)
        run_id = store.start_run(conn, trigger)
        resume_id = goal.get("resume_id") or repo.get_default_resume_id(conn)
        profile = match_repo.get_current_profile(conn, resume_id) if resume_id else None
        cities = plan_cities(conn, goal)

    summary: dict = {"resume_id": resume_id, "cities": cities}
    if not goal.get("enabled"):
        summary["note"] = "Autopilot 已暂停"
        with get_pool().connection() as conn:
            store.finish_run(conn, run_id, summary, status="skipped")
        return summary
    if profile is None:
        summary["note"] = "没有可用的简历画像，先上传并解析简历"
        with get_pool().connection() as conn:
            store.finish_run(conn, run_id, summary, status="failed", error=summary["note"])
        return summary

    try:
        keywords = plan_keywords(profile, goal)
        summary["keywords"] = keywords
        summary["search_tasks"] = len(build_search_tasks(keywords, cities))

        # ---- 2 候选：规则匹配（硬约束否决） ----
        prefs = {
            "accept_relocation": False,
            "accept_outsourcing": bool(goal.get("accept_outsourcing")),
            "accept_internship": bool(goal.get("accept_internship", True)),
            "accept_parttime": False,
        }
        if cities:
            prefs["target_cities"] = cities
        with get_pool().connection() as conn:
            jobs = match_repo.list_current_job_profiles(conn)
            done_ids = store.queued_job_ids(conn) | store.contacted_job_ids(conn)
            sent_today = store.sent_today(conn)
            pending = store.pending_count(conn)
            urls = dict(conn.execute("SELECT id, url FROM job").fetchall())
            sources = dict(conn.execute("SELECT id, source FROM job").fetchall())
            missions = mission_mod.list_missions(conn, active_only=True)
            silent = mission_mod.silent_companies(conn)
            # 黑板（阶段 1）：判过的岗位不再占候选名额；对话里说的约束参与过滤
            from ..agent import state as bb
            pkey = decide._digest_key(profile)
            settled = bb.settled_job_ids(conn, resume_id, pkey)
            mem = bb.memory_filters(conn)

        # 有任务时，城市以任务为准（任务说"广州 agent"，就不该被偏好里的深圳挡掉）
        if missions:
            mcities = sorted({m["city"] for m in missions})
            prefs["target_cities"] = mcities
            cities = mcities
        results = rank(profile, jobs, prefs, {})
        by_id = {j["job_id"]: j for j in jobs}
        work_years = (profile.get("basic") or {}).get("work_years")
        excl_words = [w for w in (goal.get("exclude_title_words") or []) if w] + mem["exclude_titles"]
        excl_comp = [w for w in (goal.get("exclude_companies") or []) if w] + mem["exclude_companies"]
        if mem["only_cities"]:
            cities = [x for x in cities if x in mem["only_cities"]] or mem["only_cities"]

        cands, gated = [], {"rejected": 0, "contacted": 0, "seniority": 0, "excluded": 0, "no_url": 0, "city": 0,
                            "silent": 0, "off_mission": 0, "settled": 0, "constraint": 0}
        for r in results:
            job = by_id.get(r.job_id) or {}
            if r.decision.value == "reject":
                gated["rejected"] += 1
                continue
            if r.job_id in done_ids:
                gated["contacted"] += 1
                continue
            if r.job_id in settled:
                gated["settled"] += 1  # 已判过不合适 / 刚失败过，有效期内不重判
                continue
            if sources.get(r.job_id) != "boss" or not urls.get(r.job_id):
                gated["no_url"] += 1  # 只在 BOSS 打招呼
                continue
            if not _city_ok(job.get("city"), cities):
                gated["city"] += 1
                continue
            title = job.get("title") or ""
            if any(w in title for w in excl_words) or any(w in (job.get("company") or "") for w in excl_comp):
                gated["excluded"] += 1
                continue
            if (mem["exclude_outsourcing"] or not goal.get("accept_outsourcing", True)) and bb.looks_outsourcing(job):
                gated["constraint"] += 1
                continue
            if decide.rule_seniority_block(job, work_years):
                gated["seniority"] += 1
                continue
            if (job.get("company") or "").lower() in silent:
                gated["silent"] += 1  # 这家公司之前打过招呼没回，不再打扰
                continue
            if missions:
                hit = next((m for m in missions if m["remaining"] > 0 and _city_ok(job.get("city"), [m["city"]])
                            and mission_mod.title_matches(title, m["match_terms"])), None)
                if hit is None:
                    gated["off_mission"] += 1
                    continue
                job = {**job, "_mission": hit["id"]}
            cands.append((r, job))
        summary["gated"] = gated
        summary["candidates"] = len(cands)
        await say(f"规则筛完剩 {len(cands)} 个候选（否决 {gated['rejected']}，已沟通 {gated['contacted']}，已判过 {gated['settled']}，约束排除 {gated['constraint']}，资历不符 {gated['seniority']}）")

        # 规则分只用来决定"先让模型看哪些"，不是最终结论
        cands.sort(key=lambda x: -((x[0].score or 0) * (0.5 + 0.5 * x[0].confidence)))
        to_judge = cands[:LLM_MAX]

        # ---- 7 补全清单：候选里只有摘要的 ----
        with get_pool().connection() as conn:
            enrich = store.digest_jobs_to_enrich(conn, [r.job_id for r, _ in cands[:40]])
            texts = {j["job_id"]: store.job_raw_text(conn, j["job_id"]) for _, j in to_judge}
        summary["to_enrich"] = len(enrich)

        # ---- 4 判断 ----
        judged = await decide.judge_batch(
            profile, [(j, texts.get(j["job_id"], "")) for _, j in to_judge], goal.get("greet_style") or ""
        )
        summary["judged"] = len(judged)
        await say(f"模型判断了 {len(judged)} 个岗位")

        # ---- 5/6 校验 + 入队 ----
        quota = max(0, int(goal.get("daily_greet") or 0) - sent_today - pending)
        min_fit = float(goal.get("min_fit") or 0)
        source_text = decide.profile_source_text(profile)
        picks = []
        for r, job in to_judge:
            v = judged.get(r.job_id)
            if not v:
                continue
            # 阈值必须作用在"最终展示的分"上：之前比的是原始 fit，入队的却是打过置信度折扣的分，
            # 实测出现 min_fit=55 但队列里全是 41-53 分的岗位
            final_fit = round(v["fit"] * (0.6 + 0.4 * v["confidence"]), 1)
            if final_fit < min_fit or v["verdict"] == "跳过" or v["seniority_mismatch"]:
                continue
            msg, issues = decide.validate_message(v["message"], source_text, job.get("title") or "")
            if msg is None:
                logger.info("job=%s 话术未过校验 %s，改用保底话术", r.job_id, issues)
                msg = decide.fallback_message(job.get("title") or "", profile, v["highlights"])
            picks.append({
                "mission_id": job.get("_mission"),
                "job_id": r.job_id, "url": urls[r.job_id], "title": job.get("title"),
                "company": job.get("company"), "fit": final_fit,
                "reason": v["reason"], "message": msg,
            })
        picks.sort(key=lambda p: -p["fit"])
        # 写回黑板：每个送去判断的岗位都留下结论，下一轮不再重判
        if not dry_run:
            picked = {p["job_id"] for p in picks}
            rows = []
            for r, job in to_judge:
                v = judged.get(r.job_id)
                if r.job_id in picked:
                    rows.append({"job_id": r.job_id, "verdict": "greet", "fit": v and v["fit"], "reason": v and v["reason"]})
                elif v is None:
                    rows.append({"job_id": r.job_id, "verdict": "failed", "reason": "模型这一批没返回结果"})
                else:
                    ff = round(v["fit"] * (0.6 + 0.4 * v["confidence"]), 1)
                    why = "资历不符" if v["seniority_mismatch"] else (f"匹配 {ff} 低于门槛 {min_fit:g}" if ff < min_fit else (v["verdict"] or "模型判断跳过"))
                    rows.append({"job_id": r.job_id, "verdict": "skip", "fit": ff, "reason": f"{why}；{v['reason']}"})
            with get_pool().connection() as conn:
                bb.record_decisions(conn, resume_id, pkey, rows)
        added = 0
        # 任务额度：每个任务最多再入队 remaining 个
        left = {m["id"]: m["remaining"] for m in missions}
        chosen = []
        for p in picks:
            mid = p.get("mission_id")
            if mid is not None:
                if left.get(mid, 0) <= 0:
                    continue
                left[mid] -= 1
            chosen.append(p)
        picks = chosen
        if not dry_run:
            with get_pool().connection() as conn:
                status = "review" if goal.get("require_approval", False) else "pending"
                for p in picks[:quota]:
                    if store.enqueue_greet(conn, p, run_id, status):
                        added += 1
                for m in missions:
                    got = sum(1 for p in picks[:quota] if p.get("mission_id") == m["id"])
                    mission_mod.mark_round(conn, m["id"], f"本轮从库里选出 {got} 个；还差 {max(0, m['remaining'] - got)} 个")
        summary.update({
            "qualified": len(picks), "quota": quota, "queued": added,
            "top": [{"title": p["title"], "company": p["company"], "fit": p["fit"], "reason": p["reason"]} for p in picks[:5]],
            "dry_run": dry_run,
            "missions": [{"id": m["id"], "city": m["city"], "direction": m["direction"], "remaining": left.get(m["id"], 0)} for m in missions],
            "elapsed_s": round(time.monotonic() - t0, 1),
        })
        await say(f"{len(picks)} 个达标，今日剩余额度 {quota}，新加入打招呼队列 {added} 个")
        with get_pool().connection() as conn:
            store.finish_run(conn, run_id, summary)
        summary["enrich"] = enrich  # 不写库：只回给调用方（扩展）
        if dry_run:
            summary["preview"] = picks[:quota or 10]
            summary["rejected_by_model"] = [
                {"title": j.get("title"), **{k: judged[r.job_id][k] for k in ("fit", "reason", "seniority_mismatch")}}
                for r, j in to_judge if r.job_id in judged and judged[r.job_id]["fit"] * (0.6 + 0.4 * judged[r.job_id]["confidence"]) < min_fit
            ][:15]
        summary["run_id"] = run_id
        return summary
    except Exception as exc:  # noqa: BLE001
        logger.exception("autopilot 循环失败")
        with get_pool().connection() as conn:
            store.finish_run(conn, run_id, summary, status="failed", error=f"{type(exc).__name__}: {exc}")
        raise


def plan_for_extension() -> dict:
    """扩展每次唤醒先问"这轮该干什么"：搜索任务、补全清单、打招呼额度。"""
    with get_pool().connection() as conn:
        store.ensure_schema(conn)
        goal = ap_settings.effective(conn)
        resume_id = goal.get("resume_id") or repo.get_default_resume_id(conn)
        profile = match_repo.get_current_profile(conn, resume_id) if resume_id else None
        cities = plan_cities(conn, goal)
        sent_today = store.sent_today(conn)
        pending = store.pending_count(conn)
    keywords = plan_keywords(profile or {}, goal)
    with get_pool().connection() as conn:
        missions = mission_mod.list_missions(conn, active_only=True)
    tasks: list[dict] = []
    if missions:
        # 有任务：只搜任务需要的（城市 × 任务词），差得越多排越前
        from ..discover.platform_urls import boss_search_url

        for m in sorted(missions, key=lambda x: -x["remaining"]):
            if m["remaining"] <= 0:
                continue
            for kw in m["search_terms"]:
                url = boss_search_url(m["city"], kw)
                if url:
                    tasks.append({"platform": "boss", "city": m["city"], "keyword": kw, "url": url, "mission_id": m["id"]})
        keywords = sorted({t["keyword"] for t in tasks})
        cities = sorted({t["city"] for t in tasks})
    else:
        tasks = build_search_tasks(keywords, cities)
    return {
        "enabled": bool(goal.get("enabled")) and profile is not None,
        "keywords": keywords,
        "cities": cities,
        "missions": [{"id": m["id"], "city": m["city"], "direction": m["direction"], "target": m["target"],
                      "sent": m["sent"], "remaining": m["remaining"]} for m in missions],
        "search_tasks": tasks,
        "greet_remaining_today": max(0, int(goal.get("daily_greet") or 0) - sent_today),
        "pending_greets": pending,
        "interval_min": int(goal.get("interval_min") or 120),
        "pages_per_keyword": max(1, min(int(goal.get("pages_per_keyword") or 3), 5)),
    }
