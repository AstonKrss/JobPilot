"""Autopilot HTTP 接口。

给扩展用
    GET  /api/autopilot/plan           这轮该搜什么（搜索任务、额度）
    POST /api/autopilot/cycle          抓完一批后触发一轮决策（同步返回补全清单）
    POST /api/autopilot/greets/claim   领打招呼任务
    POST /api/autopilot/greets/{id}/report  回报：sent / failed / skipped

给页面用
    GET  /api/autopilot/dashboard      看板：统计、队列、HR 回复、最近几轮
    GET/PUT /api/autopilot/goal        目标设置
"""

from __future__ import annotations

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from ..db.pool import get_pool
from . import cycle, live, mission as mission_mod, settings as ap_settings, store

router = APIRouter(prefix="/api/autopilot", tags=["autopilot"])


class GoalPatch(BaseModel):
    enabled: bool | None = None
    require_approval: bool | None = None
    max_keywords: int | None = None
    pages_per_keyword: int | None = None
    resume_id: int | None = None
    keywords: list[str] | None = None
    cities: list[str] | None = None
    daily_greet: int | None = None
    min_fit: float | None = None
    accept_internship: bool | None = None
    accept_outsourcing: bool | None = None
    exclude_title_words: list[str] | None = None
    exclude_companies: list[str] | None = None
    greet_style: str | None = None
    interval_min: int | None = None


class ClaimReq(BaseModel):
    limit: int = 3


class ReviewReq(BaseModel):
    ids: list[int]
    action: str  # approve | skip | edit | unapprove
    message: str | None = None


class ReportReq(BaseModel):
    status: str
    error: str | None = None


class RetryPartialReq(BaseModel):
    ids: list[int] | None = None


class ReleaseGreetsReq(BaseModel):
    ids: list[int]
    note: str | None = None


@router.get("/goal")
def get_goal() -> dict:
    with get_pool().connection() as conn:
        return store.get_goal(conn)


@router.put("/goal")
def put_goal(patch: GoalPatch) -> dict:
    data = patch.model_dump(exclude_none=True)
    if "daily_greet" in data and not 0 <= data["daily_greet"] <= 80:
        raise HTTPException(status_code=400, detail="daily_greet 取值 0-80（BOSS 每日主动沟通有上限）")
    if "interval_min" in data and data["interval_min"] < 30:
        raise HTTPException(status_code=400, detail="interval_min 至少 30 分钟，避免高频操作账号")
    with get_pool().connection() as conn:
        return store.update_goal(conn, data)


@router.get("/plan")
def get_plan() -> dict:
    plan = cycle.plan_for_extension()
    from ..agent import state as bb
    with get_pool().connection() as conn:
        h = bb.health(conn, "boss")
    if h["cooling"]:
        # 冷却中：不搜 BOSS，只用库存判断 + 打招呼 + 同步 HR
        plan = {**plan, "search_tasks": [], "cooling": True, "cooldown_until": h["cooldown_until"]}
    return plan


@router.post("/cycle")
async def post_cycle(trigger: str = "extension", dry_run: bool = False) -> dict:
    return await cycle.run_cycle(trigger=trigger, dry_run=dry_run)


@router.get("/selftest")
def selftest() -> dict:
    """不碰数据库、不调模型的自检：闸门、话术校验、搜索词。返回每项 PASS/FAIL。"""
    from . import decide

    prof = {"basic": {"work_years": 0.4}, "skills": [{"name": n} for n in ("Java", "Python", "FastAPI", "RAG")],
            "projects": [{"name": "求职 Agent", "tech": ["FastAPI"], "highlights": ["向量召回"]}]}
    src = decide.profile_source_text(prof)
    cases = {
        "学生投高级岗被拦": decide.rule_seniority_block({"title": "高级ai工程师", "exp_min": 1}, 0.4),
        "学生投3年以上被拦": decide.rule_seniority_block({"title": "Java开发", "exp_min": 3}, 0.4),
        "实习岗不拦": not decide.rule_seniority_block({"title": "后端开发实习生", "exp_min": None}, 0.4),
        "真实话术放行": decide.validate_message("您好，看到在招后端开发实习生。我用 FastAPI 和 RAG 做过 Agent 项目，希望能聊聊。", src, "后端开发实习生")[0] is not None,
        "编造数字和技术名被拦": decide.validate_message("您好，我用 Kubernetes 支撑过日均 3000 万请求，希望能聊聊。", src, "后端开发")[0] is None,
        "占位符被拦": decide.validate_message("您好【公司】HR，我对岗位很感兴趣，希望进一步沟通。", src, "x")[0] is None,
        "保底话术过校验": decide.validate_message(decide.fallback_message("后端开发实习生", prof, []), src, "后端开发实习生")[0] is not None,
        "搜索词非空且带实习": all(k.endswith("实习") for k in cycle.plan_keywords(prof, {"keywords": [], "accept_internship": True})),
        "资历不符 fit 封顶 40": decide._normalize({"fit": 90, "seniority_mismatch": True})["fit"] == 40,
    }
    return {"ok": all(cases.values()), "cases": {k: ("PASS" if v else "FAIL") for k, v in cases.items()}}


@router.post("/greets/claim")
def claim(req: ClaimReq) -> dict:
    with get_pool().connection() as conn:
        goal = ap_settings.effective(conn)
        if not goal.get("enabled"):
            return {"items": [], "note": "Autopilot 已暂停"}
        remaining = max(0, int(goal.get("daily_greet") or 0) - store.sent_today(conn))
        limit = max(0, min(req.limit, remaining, 10))
        items = store.claim_greets(conn, limit) if limit else []
    return {"items": items, "remaining_today": remaining}


@router.post("/greets/review")
def review(req: ReviewReq) -> dict:
    if not req.ids:
        raise HTTPException(status_code=400, detail="ids 不能为空")
    if req.message is not None:
        req.message = req.message.strip()
        if not 10 <= len(req.message) <= 300:
            raise HTTPException(status_code=400, detail="话术长度 10-300 字")
    with get_pool().connection() as conn:
        try:
            n = store.review_greets(conn, req.ids, req.action, req.message)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"updated": n}


@router.get("/resume")
def current_resume() -> dict:
    """确认页展示"这次用的是哪份简历"。"""
    from ..db import repo

    with get_pool().connection() as conn:
        goal = store.get_goal(conn)
        rid = goal.get("resume_id") or repo.get_default_resume_id(conn)
        row = conn.execute("SELECT id, file_name FROM resume WHERE id = %s", (rid,)).fetchone() if rid else None
    return {"resume_id": row[0], "file_name": row[1], "url": f"/api/resumes/{row[0]}/file"} if row else {"resume_id": None}


@router.get("/suggestions")
def suggestions() -> dict:
    from . import suggest
    with get_pool().connection() as conn:
        return suggest.build(conn)


@router.post("/greets/{greet_id}/report")
def report(greet_id: int, req: ReportReq) -> dict:
    with get_pool().connection() as conn:
        try:
            res = store.report_greet(conn, greet_id, req.status, (req.error or None))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if res is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return res


@router.post("/greets/retry-partial")
def retry_partial(req: RetryPartialReq | None = None) -> dict:
    """把「只发了平台默认招呼语」的岗位重新放回队列，补发自定义话术（P1-6）。"""
    with get_pool().connection() as conn:
        n = store.retry_partial_greets(conn, req.ids if req else None)
    return {"updated": n}


@router.post("/greets/release")
def release_greets(req: ReleaseGreetsReq) -> dict:
    """把本轮领取但未执行的打招呼任务还回 pending（登录/验证码/额度中止时，P1-7）。"""
    with get_pool().connection() as conn:
        n = store.release_greets(conn, req.ids, req.note or "")
    return {"released": n}


class HrDecision(BaseModel):
    approve: bool
    reply: str | None = None


@router.post("/hr-actions/{action_id}/decide")
def hr_decide(action_id: int, req: HrDecision) -> dict:
    with get_pool().connection() as conn:
        ok = store.decide_hr_action(conn, action_id, req.approve, (req.reply or "").strip() or None)
    if not ok:
        raise HTTPException(status_code=409, detail="这条请求已经处理过了")
    return {"ok": True}


@router.post("/hr-actions/claim")
def hr_claim() -> dict:
    with get_pool().connection() as conn:
        return {"items": store.claim_hr_actions(conn)}


@router.post("/hr-actions/{action_id}/report")
def hr_report(action_id: int, req: ReportReq) -> dict:
    with get_pool().connection() as conn:
        store.report_hr_action(conn, action_id, req.status == "sent", req.error)
    return {"ok": True}


class MissionReq(BaseModel):
    text: str
    start: bool = True


@router.post("/missions")
async def create_mission(req: MissionReq) -> dict:
    """一句话下任务：目标城市 + 方向 + 数量（不预设城市/方向）。

    解析成 城市 × 方向 × 数量，存起来，然后立刻：
      1) 用库里现有岗位跑一轮判断（够的话直接入队打招呼）
      2) 通知扩展去 BOSS 按任务词搜索补货（库里不够时）
    之后每一轮（定时 / 扩展心跳）都会接着做，直到每个任务发满。
    """
    from ..db import match_repo, repo

    text = (req.text or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail="说一下要投什么：目标城市 + 岗位方向 + 数量")
    with get_pool().connection() as conn:
        mission_mod.ensure_schema(conn)
        goal = store.get_goal(conn)
        rid = goal.get("resume_id") or repo.get_default_resume_id(conn)
        profile = match_repo.get_current_profile(conn, rid) if rid else None
        cities = cycle.plan_cities(conn, goal)
        default_city = cities[0] if cities else ""
        cap = int(goal.get("daily_greet") or 0)
        remaining = max(1, cap - store.sent_today(conn)) if cap else 0
        default_count = max(1, min(remaining or cap or 5, 50))
    student = cycle._is_student(profile or {})
    items = await mission_mod.parse(text, student=student, default_city=default_city, default_count=default_count)
    if not items:
        raise HTTPException(status_code=422, detail="没听懂要投哪个城市、什么方向；请说明目标城市、方向和数量")
    with get_pool().connection() as conn:
        ids = mission_mod.create(conn, text, items)
        if req.start:
            store.update_goal(conn, {"enabled": True})
    result = {"missions": items, "ids": ids}
    if req.start:
        result["first_round"] = await cycle.run_cycle(trigger="mission")
        result["first_round"].pop("enrich", None)
        with get_pool().connection() as conn:
            store.request_run(conn)  # 让扩展去 BOSS 补货 + 发招呼
            result["extension"] = store.ext_status(conn)
    return result


@router.get("/missions")
def get_missions() -> dict:
    with get_pool().connection() as conn:
        mission_mod.refresh_done(conn)
        return {"items": mission_mod.list_missions(conn)}


@router.post("/missions/{mission_id}/{action}")
def mission_action(mission_id: int, action: str) -> dict:
    status = {"pause": "paused", "resume": "active", "cancel": "cancelled"}.get(action)
    if not status:
        raise HTTPException(status_code=400, detail="action 只能是 pause / resume / cancel")
    with get_pool().connection() as conn:
        found = mission_mod.set_status(conn, mission_id, status)
    if not found:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"ok": True}


AGENT_LEGACY = False   # True = 回到扩展自己编排的旧流程（阶段 2 出问题时一键回退）


@router.post("/run-now")
def run_now() -> dict:
    """网页按钮 / agent 调用：让浏览器扩展立即跑一整轮（搜索 → 补全 → 判断 → 打招呼 → 同步回复）。
    扩展每分钟来取一次，所以最多 1 分钟内开始。"""
    with get_pool().connection() as conn:
        ext = store.ext_status(conn) or {}
        from ..agent import state as bb
        h = bb.health(conn, "boss")
        if h["cooling"]:
            return {"ok": False, "cooling": True, "note": f"BOSS 风控冷却中，{h['cooldown_until'][11:16]} 后再搜", "extension": ext}
        # 正在跑就不再排一轮（2026-12-16：叠跑导致三城首页全空）
        if ext.get("running"):
            return {"ok": False, "busy": True, "note": "扩展正在跑一轮，结束后再触发", "extension": ext}
        if AGENT_LEGACY:
            store.request_run(conn)
            return {"ok": True, "extension": store.ext_status(conn)}
        from ..agent import actions
        if actions.lock_status(conn)["running"]:
            return {"ok": False, "busy": True, "note": "已有一轮在跑", "extension": ext}
        from ..tasks import queue
        queue.enqueue(conn, "agent_run", {"trigger": "web"})
        return {"ok": True, "extension": ext, "note": "已开始一轮（后端编排）"}


@router.get("/ext/poll")
def ext_poll(running: bool = False, version: str | None = None) -> dict:
    from ..agent import actions
    with get_pool().connection() as conn:
        r = store.poll_run(conn, running, version)
        r["actions"] = actions.pending_count(conn) > 0
        # 阶段 2：run-now 已由后端 runtime 处理；只有 AGENT_LEGACY 模式才让扩展自己跑旧流程
        r["legacy"] = AGENT_LEGACY
        if not AGENT_LEGACY:
            r["run"] = False
    return r


class SettingsPatch(BaseModel):
    scope: str = "always"          # always = 长期；today = 只对今天
    changes: dict
    note: str | None = None


@router.get("/settings")
def get_settings() -> dict:
    """长期设置 + 今天的临时设置 + 实际生效值。"""
    with get_pool().connection() as conn:
        eff = ap_settings.effective(conn)
        sent = store.sent_today(conn)
        return {
            "goal": store.get_goal(conn),
            "today": ap_settings.today_overrides(conn),
            "effective": {k: eff[k] for k in ("enabled", "daily_greet", "daily_greet_unlimited", "min_fit",
                                              "interval_min", "cities", "keywords") if k in eff},
            "sent_today": sent,
            "remaining_today": max(0, eff["daily_greet"] - sent),
            "hard_cap": ap_settings.HARD_CAP,
            "summary": ap_settings.describe(eff, sent),
        }


@router.put("/settings")
def put_settings(req: SettingsPatch) -> dict:
    if req.scope not in ("always", "today"):
        raise HTTPException(status_code=400, detail="scope 只能是 always / today")
    changes = dict(req.changes or {})
    if "daily_greet" in changes and changes["daily_greet"] is not None:
        v = int(changes["daily_greet"])
        if v != -1 and not 0 <= v <= ap_settings.HARD_CAP:
            raise HTTPException(status_code=400, detail=f"上限 0-{ap_settings.HARD_CAP}，-1 表示今天不设上限")
    with get_pool().connection() as conn:
        res = ap_settings.apply_intent(conn, {"scope": req.scope, "changes": changes}, note=req.note or "网页设置")
    return {**res, **get_settings()}


@router.delete("/settings/today")
def clear_today_settings() -> dict:
    with get_pool().connection() as conn:
        n = ap_settings.clear_today(conn)
    return {"cleared": n, **get_settings()}


@router.get("/dashboard")
def dashboard(limit: int = 100) -> dict:
    with get_pool().connection() as conn:
        return {
            "goal": store.get_goal(conn),
            "effective": (lambda e: {"daily_greet": e["daily_greet"], "unlimited": e["daily_greet_unlimited"],
                                      "enabled": e["enabled"], "min_fit": e["min_fit"], "today": e["overrides"]})(ap_settings.effective(conn)),
            "stats": store.stats(conn),
            "greets": store.list_greets(conn, limit),
            "runs": store.last_runs(conn, 8),
            "hr_actions": store.list_hr_actions(conn, 30),
            "extension": store.ext_status(conn),
            "missions": (mission_mod.refresh_done(conn), mission_mod.list_missions(conn))[1],
        }


class ProgressReq(BaseModel):
    text: str
    stage: str | None = None
    level: str = "info"
    data: dict | None = None


@router.get("/extension-health")
def extension_health() -> dict:
    """扩展与采集自诊断：扩展在线/运行状态 + 最近轮次失败信息 + 待执行动作数。"""
    from ..agent import actions, state as bb
    with get_pool().connection() as conn:
        ext = store.ext_status(conn)
        runs = store.last_runs(conn, limit=5)
        lock = actions.lock_status(conn)
        boss = bb.health(conn, "boss")
        try:
            pending = actions.pending_count(conn)
        except Exception:
            pending = 0
    failed = [r for r in runs if (r.get("status") or "") == "failed"]
    timeout_runs = [r for r in runs if "timeout" in str(r.get("error") or "").lower()]
    checks = []
    if not ext.get("online"):
        checks.append("扩展离线：确认浏览器已加载扩展、打开 BOSS 聊天/岗位页并检查扩展弹窗的后端地址")
    if ext.get("running"):
        checks.append("扩展正在运行一轮，稍候再看进度")
    if lock.get("running"):
        checks.append(f"后端有一轮正在跑（锁到 {str(lock.get('until') or '')[11:16]}）")
    if timeout_runs:
        checks.append("最近一轮超时被强制结束：" + (timeout_runs[0].get("error") or ""))
    if failed:
        checks.append("最近失败：" + (failed[0].get("error") or "请查看 Autopilot 日志"))
    if boss.get("cooling"):
        checks.append(f"BOSS 冷却中（到 {str(boss.get('cooldown_until') or '')[11:16]}）")
    if not checks:
        checks.append("扩展在线，最近一轮未见失败")
    return {"extension": ext, "last_runs": runs, "pending_actions": pending, "lock": lock,
            "checks": checks, "summary": "扩展诊断：" + "；".join(checks)}


@router.post("/ext/progress")
def ext_progress(req: ProgressReq) -> dict:
    """扩展每走一步上报一次，右栏实时显示。"""
    with get_pool().connection() as conn:
        live.add(conn, req.text, stage=req.stage, level=req.level, source="extension", data=req.data)
    return {"ok": True}


@router.get("/live")
def live_feed(after: int = 0) -> dict:
    """右栏进度：事件 + 当前状态（是否在跑、当前阶段、今日额度）。"""
    with get_pool().connection() as conn:
        ev = live.since(conn, after)
        eff = ap_settings.effective(conn)
        sent = store.sent_today(conn)
        ext = store.ext_status(conn)
        runs = store.last_runs(conn, 1)
        from ..agent import actions as _actions, state as bb
        lock = _actions.lock_status(conn)
        boss = bb.health(conn, "boss")
        mem = bb.active_memory(conn)
    last_stage = next((e["stage"] for e in reversed(ev) if e.get("stage")), None)
    return {
        "events": ev,
        "running": bool((ext or {}).get("running")) or bool(lock.get("running")) or bool(runs and runs[0].get("status") == "running"),
        "stage": last_stage,
        "extension": ext,
        "lock": lock,
        "quota": {"sent": sent, "cap": eff["daily_greet"], "unlimited": eff["daily_greet_unlimited"]},
        "enabled": eff.get("enabled"),
        "last_run": runs[0] if runs else None,
        "boss": boss,
        "constraints": [{"kind": m["kind"], "scope": m["scope"], "text": m["source_text"]} for m in mem],
    }


@router.get("/llm-check")
async def llm_check() -> dict:
    """诊断模型接口连通性：分别试直连 / LLM_PROXY / 常见本机代理端口，返回真实错误。"""
    import time as _t
    import httpx
    from ..config import settings as s
    url = s.llm_base_url.rstrip("/") + "/models"
    out = []
    cands = [("direct", None), ("LLM_PROXY", getattr(s, "llm_proxy", "") or None)]
    for port in (7890, 7897, 10809, 10808, 1080, 33210):
        cands.append((f"127.0.0.1:{port}", f"http://127.0.0.1:{port}"))
    seen = set()
    for name, px in cands:
        if (px in seen) or (name == "LLM_PROXY" and not px):
            continue
        seen.add(px)
        t0 = _t.monotonic()
        try:
            async with httpx.AsyncClient(timeout=8, proxy=px, trust_env=False) as c:
                r = await c.get(url, headers={"Authorization": f"Bearer {s.llm_api_key}"})
            out.append({"via": name, "ok": r.status_code < 500, "status": r.status_code, "ms": int((_t.monotonic()-t0)*1000)})
        except Exception as e:  # noqa: BLE001
            out.append({"via": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}", "ms": int((_t.monotonic()-t0)*1000)})
    return {"url": url, "configured_proxy": getattr(s, "llm_proxy", ""), "results": out}


@router.get("/llm-chat-check")
async def llm_chat_check(json_mode: bool = True) -> dict:
    """真实打一次 chat/completions，原样返回状态码和响应体，定位 503 根因。"""
    import time as _t
    import httpx
    from ..config import settings as s
    from ..llm.deepseek import _build_headers
    payload = {"model": s.llm_model, "messages": [{"role": "system", "content": "只输出 JSON"}, {"role": "user", "content": '返回 {"ok": true}'}], "max_tokens": 1024}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    if s.llm_disable_thinking:
        if "deepseek" in str(s.llm_model).lower():
            payload["thinking"] = {"type": "disabled"}
        payload["temperature"] = 0
    out = []
    for name, px in (("direct", None), ("proxy", s.llm_proxy or None)):
        t0 = _t.monotonic()
        try:
            async with httpx.AsyncClient(timeout=40, proxy=px, trust_env=False) as c:
                r = await c.post(s.llm_base_url.rstrip("/") + "/chat/completions", json=payload, headers=_build_headers("diag"))
            content_ok = False
            try:
                content_ok = bool(r.json().get("choices", [{}])[0].get("message", {}).get("content"))
            except Exception:
                pass
            out.append({"via": name, "status": r.status_code, "ok": r.status_code == 200 and content_ok,
                        "content_ok": content_ok, "body": r.text[:400], "ms": int((_t.monotonic()-t0)*1000)})
        except Exception as e:  # noqa: BLE001
            out.append({"via": name, "ok": False, "error": f"{type(e).__name__}: {str(e)[:200]}", "ms": int((_t.monotonic()-t0)*1000)})
    return {"model": s.llm_model, "results": out}


class RiskReq(BaseModel):
    platform: str = "boss"
    note: str = ""


@router.post("/ext/risk")
def ext_risk(req: RiskReq) -> dict:
    """扩展遇到风控（环境异常/验证码）时上报：平台进入冷却，期间不再发起搜索。"""
    from ..agent import state as bb
    with get_pool().connection() as conn:
        until = bb.mark_risk(conn, req.platform, req.note)
        live.add(conn, f"{req.platform} 风控：{req.note}，冷却到 {until.astimezone(bb.TZ).strftime('%H:%M')}",
                 stage="风控", level="error", source="backend")
    return {"ok": True, "cooldown_until": until.isoformat()}


@router.get("/agent/tools")
def agent_tools() -> dict:
    from ..agent import tools as T
    return {"tools": T.describe()}


@router.get("/agent/why/{job_id}")
async def agent_why(job_id: int) -> dict:
    from ..agent import tools as T
    return await T.call("why_job", job_id=job_id)


# ---------------- 阶段 2：浏览器动作队列 ----------------
from fastapi import APIRouter as _AR  # noqa: E402

agent_router = _AR(prefix="/api/agent", tags=["agent"])


class ActionResult(BaseModel):
    ok: bool
    result: dict | None = None


@agent_router.post("/actions/claim")
def agent_claim() -> dict:
    from ..agent import actions
    with get_pool().connection() as conn:
        store.poll_run(conn, True)       # 领动作也算心跳
        return {"action": actions.claim(conn)}


@agent_router.post("/actions/{action_id}/result")
def agent_result(action_id: int, req: ActionResult) -> dict:
    from ..agent import actions
    with get_pool().connection() as conn:
        return {"ok": actions.report(conn, action_id, req.ok, req.result)}


@agent_router.post("/run")
async def agent_run(dry_run: bool = False) -> dict:
    """直接跑一轮（同步等待，调试用）。正常入口是 /api/autopilot/run-now（异步入队）。"""
    from ..agent import runtime
    return await runtime.execute(trigger="api", dry_run=dry_run)


@agent_router.get("/status")
def agent_status() -> dict:
    from ..agent import actions, state
    with get_pool().connection() as conn:
        return {"lock": actions.lock_status(conn), "pending_actions": actions.pending_count(conn),
                "boss": state.health(conn, "boss"), "legacy": AGENT_LEGACY}
