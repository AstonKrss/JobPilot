"""Agent Runtime（阶段 2）：一轮 Autopilot 由后端编排，扩展只执行原子动作。

阶段 2 的计划是**固定步骤**（等于把 background.js 的 runAutopilot 搬到后端），
但每一步都"观察 → 决定"，不再一条路走到黑：

    1 use_inventory   先用库存判断一轮：任务能被库存填满就不去搜
    2 search_platform 逐词搜 BOSS；每个词观察结果
                        · 新增 0 且连续 2 个词都是 0 → 这个城市换下一个
                        · 出现风控 → 标记冷却，整步停止
                        · 预算（BOSS 请求数）用完 → 停止
    3 judge           搜到新岗位才再判断一次
    4 enrich_details  补全候选里只有摘要的（有上限）
    5 judge           补全有结果才再判断
    6 greet           按今日额度逐个打招呼；登录/验证/额度用完 → 停
    7 handle_hr       执行你已同意的 HR 请求
    8 sync_hr         同步 HR 回复
    9 report          汇总写进事件流和对话

阶段 3 再把第 1-8 步换成由规划器动态生成。
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
import uuid
from dataclasses import dataclass, field

from ..db.pool import get_pool
from . import actions, state

logger = logging.getLogger(__name__)

# 整轮硬超时（秒）。P1-8：模型网关 2026-12-18 实测单次调用 775 秒，
# 旧逻辑没有总超时，一轮卡了 50 分钟。25 分钟足够完成搜索+判断+补全+打招呼。
RUN_TIMEOUT_S = 25 * 60


@dataclass
class Budget:
    boss_requests: int = 60       # 搜索页 + 详情页 + 打招呼页
    seconds: int = 15 * 60
    enrich: int = 10
    greets: int = 8
    used_boss: int = 0
    started: float = field(default_factory=time.monotonic)

    def boss_left(self) -> int:
        return self.boss_requests - self.used_boss

    def time_left(self) -> float:
        return self.seconds - (time.monotonic() - self.started)

    def exhausted(self) -> str | None:
        if self.boss_left() <= 0:
            return "BOSS 请求预算用完"
        if self.time_left() <= 0:
            return "时间预算用完"
        return None


class Run:
    def __init__(self, trigger: str, dry_run: bool = False, progress=None):
        self.id = f"r{int(time.time())}-{uuid.uuid4().hex[:4]}"
        self.trigger = trigger
        self.dry_run = dry_run
        self.budget = Budget()
        self._progress = progress
        self._bg: set = set()
        self.summary: dict = {"run": self.id, "trigger": trigger, "added": 0, "enriched": 0,
                              "queued": 0, "greeted": 0, "hr_done": 0, "steps": []}

    def say(self, text: str, stage: str | None = None, level: str = "info") -> None:
        from ..autopilot import live
        logger.info("[runtime %s] %s", self.id, text)
        try:
            with get_pool().connection() as conn:
                live.add(conn, text, stage=stage, level=level, source="agent", data={"run": self.id})
        except Exception:  # noqa: BLE001
            pass
        # P1-8：把每一条阶段消息同步成 task_queue.progress（原来是空的），
        # 让任务列表能看到这一轮跑到哪了；progress 回调本身带协作式取消检查
        if self._progress is not None:
            async def _emit() -> None:
                try:
                    await self._progress(text)
                except Exception:  # noqa: BLE001 - 进度/取消信号失败不影响主流程
                    pass

            try:
                t = asyncio.get_running_loop().create_task(_emit())
                # 持有引用直到完成，避免任务在执行中被回收（asyncio 只保留弱引用）
                self._bg.add(t)
                t.add_done_callback(self._bg.discard)
            except RuntimeError:
                pass

    def step(self, name: str, **info) -> None:
        self.summary["steps"].append({"step": name, **info})


async def _pause(lo: float, hi: float) -> None:
    await asyncio.sleep(lo + random.random() * (hi - lo))


def _risky(res: dict) -> str | None:
    txt = " ".join(str(res.get(k) or "") for k in ("error", "note", "reason"))
    for w in ("captcha", "验证", "异常", "安全", "login", "登录"):
        if w in txt:
            return txt[:120]
    return None


def _is_login_only(res: dict) -> bool:
    """这个失败只是「未登录」，不是平台风控。

    2026-12-17 实测：greet 返回 login 走了 mark_risk → 3 小时冷却。
    用户只是登录掉了，重新登录 1 分钟就能继续，不该被锁到半夜。
    判据：文本里有 login/登录 且没有 captcha/验证/异常/安全 这些真正的风控词。
    """
    txt = " ".join(str(res.get(k) or "") for k in ("error", "note", "reason"))
    has_login = ("login" in txt) or ("登录" in txt)
    has_risk = any(w in txt for w in ("captcha", "验证", "异常", "安全"))
    return has_login and not has_risk


async def _cycle(run: Run, label: str) -> dict:
    from ..autopilot import cycle
    res = await cycle.run_cycle(trigger=f"agent:{label}", dry_run=run.dry_run)
    run.summary["queued"] += res.get("queued", 0) or 0
    run.step("judge", label=label, candidates=res.get("candidates"), judged=res.get("judged"),
             queued=res.get("queued"), gated=res.get("gated"))
    return res


async def execute(trigger: str = "schedule", dry_run: bool = False, progress=None) -> dict:
    """跑一轮。拿不到单轮锁直接返回（不叠跑）。

    P1-8（2026-12-18 复核）：整轮硬超时 RUN_TIMEOUT_S（默认 25 分钟），
    运行中每 30 秒续一次锁（防止 40 分钟锁到期后和手动触发叠跑）。
    2026-12-18 实测：模型网关挂起时一轮跑了 50 分钟，锁 40 分钟过期后又跑了 9 分 44 秒。
    """
    run = Run(trigger, dry_run, progress=progress)
    with get_pool().connection() as conn:
        if not actions.acquire_lock(conn, run.id):
            return {"ok": False, "skipped": "busy", "note": "已有一轮在跑"}

    # 锁续期 + 心跳：每 30 秒把 agent_lock.until 往后推 15 分钟
    lock_stop = asyncio.Event()

    async def _renew_loop() -> None:
        while not lock_stop.is_set():
            try:
                await asyncio.wait_for(lock_stop.wait(), timeout=30)
            except asyncio.TimeoutError:
                try:
                    with get_pool().connection() as conn:
                        actions.renew_lock(conn, run.id, minutes=15)
                except Exception:  # noqa: BLE001 - 续期失败不中断本轮
                    logger.debug("agent_lock 续期失败", exc_info=True)

    renew_task = asyncio.create_task(_renew_loop())
    try:
        return await asyncio.wait_for(_execute(run), timeout=RUN_TIMEOUT_S)
    except asyncio.TimeoutError:
        run.say(f"本轮超过 {int(RUN_TIMEOUT_S // 60)} 分钟未完成，强制结束（模型网关或扩展无响应）",
                stage="完成", level="error")
        run.summary["error"] = f"timeout after {int(RUN_TIMEOUT_S)}s"
        return {"ok": False, "timeout": True, **run.summary}
    except Exception as exc:  # noqa: BLE001
        logger.exception("runtime 失败")
        run.say(f"本轮出错：{type(exc).__name__}: {exc}", stage="完成", level="error")
        run.summary["error"] = str(exc)
        return {"ok": False, **run.summary}
    finally:
        lock_stop.set()
        renew_task.cancel()
        try:
            await renew_task
        except (asyncio.CancelledError, Exception):  # noqa: BLE001
            pass
        with get_pool().connection() as conn:
            actions.expire_run(conn, run.id)
            actions.release_lock(conn, run.id)


async def _execute(run: Run) -> dict:
    from ..autopilot import cycle, settings as ap_settings, store

    with get_pool().connection() as conn:
        goal = ap_settings.effective(conn)
        ext = store.ext_status(conn) or {}
        boss = state.health(conn, "boss")
    if not goal.get("enabled"):
        run.say("Autopilot 已暂停，本轮跳过", stage="完成")
        return {"ok": True, "skipped": "paused", **run.summary}
    run.say(f"开始一轮（{run.trigger}）", stage="开始", level="ok")
    browser_ok = bool(ext.get("online"))
    if not browser_ok:
        run.say("扩展不在线：只做库存判断，不搜索、不打招呼", level="warn")
    if run.dry_run:
        # dry_run 的契约是「只判断，不碰 BOSS」（2026-12-16 修）
        # 实测：原实现只跳过打招呼和 HR，搜索还是会真的去 BOSS 发请求
        # （用户一轮被发了 3 页请求，和他以为的"预演"不一致）。
        # 现在所有 browser 动作一律跳过，只跑库存判断（含 LLM 判断）。
        run.say("预演模式：只做库存判断，不搜索、不补全、不打招呼、不同步 HR", level="warn")

    # 1 库存
    res = await _cycle(run, "inventory")
    plan = cycle.plan_for_extension()
    tasks = plan.get("search_tasks") or []

    # 2 搜索
    if run.dry_run:
        run.step("search_platform", skipped="dry_run")
    elif not browser_ok:
        run.step("search_platform", skipped="extension_offline")
    elif boss["cooling"]:
        run.say(f"BOSS 冷却中（到 {boss['cooldown_until'][11:16]}），本轮不搜索", stage="搜索岗位", level="warn")
        run.step("search_platform", skipped="cooling")
    elif not tasks:
        run.step("search_platform", skipped="no_tasks")
    else:
        await _search(run, tasks, int(plan.get("pages_per_keyword") or 3))
        if run.summary["added"]:
            res = await _cycle(run, "after_search")

    # 4-5 补全
    enrich = (res or {}).get("enrich") or []
    if browser_ok and enrich and not _cooling() and not run.dry_run:
        done = await _enrich(run, enrich)
        if done:
            await _cycle(run, "after_enrich")
    elif run.dry_run and enrich:
        run.step("enrich", skipped="dry_run", would_enrich=len(enrich))

    # 6 打招呼
    if browser_ok and not run.dry_run:
        await _greet(run)

    # 7-8 HR
    if browser_ok and not run.dry_run:
        await _handle_hr(run)
        r = await actions.call("boss_sync_chats", {}, run_id=run.id, timeout=240)
        run.step("sync_hr", ok=r.get("ok"), added=r.get("addedHr"))
        if r.get("addedHr"):
            run.say(f"HR 新回复 {r['addedHr']} 条", stage="同步 HR 回复", level="ok")

    if browser_ok and not run.dry_run:
        await actions.call("close_tabs", {}, run_id=run.id, timeout=30)
    s = run.summary
    run.say(f"本轮结束：新岗位 {s['added']}，补全 {s['enriched']}，入队 {s['queued']}，打招呼 {s['greeted']}"
            + (f"，HR 处理 {s['hr_done']}" if s["hr_done"] else ""), stage="完成", level="ok")
    return {"ok": True, **s}


def _cooling() -> bool:
    with get_pool().connection() as conn:
        return state.health(conn, "boss")["cooling"]


async def _search(run: Run, tasks: list[dict], pages: int) -> None:
    run.say("搜索岗位", stage="搜索岗位")
    by_city: dict[str, list[dict]] = {}
    for t in tasks:
        by_city.setdefault(t["city"], []).append(t)
    first_city = True
    for city, ts in by_city.items():
        if not first_city:
            await _pause(8, 15)        # 换城市多等（连续开三城会被返回空页）
        first_city = False
        dry_words = 0
        for t in ts:
            why = run.budget.exhausted()
            if why:
                run.say(f"{why}，停止搜索", level="warn")
                return
            if dry_words >= 2:
                run.say(f"{city} 连续 2 个词没有新岗位，换下一个城市")
                break
            pg = min(pages, max(1, run.budget.boss_left()))
            # 把「当前正在搜哪个城市哪个词」推成事件 stage（2026-12-18）：
            # 只推「搜索岗位」四个字的话，右栏在整轮搜索期间一直停在同一行，
            # 用户不知道 agent 正在干什么。
            run.say(f"正在搜索 {city}「{t['keyword']}」…", stage=f"搜索岗位 · {city}「{t['keyword']}」")
            r = await actions.call("boss_search", {"url": t["url"], "city": city, "keyword": t["keyword"], "pages": pg},
                                   run_id=run.id, timeout=60 + pg * 45)
            run.budget.used_boss += int(r.get("pages") or pg)
            with get_pool().connection() as conn:
                state.count_request(conn, "boss", int(r.get("pages") or pg))
            added = int(r.get("added") or 0)
            run.summary["added"] += added
            run.step("search", city=city, keyword=t["keyword"], added=added, scanned=r.get("scanned"), note=r.get("note"))
            run.say(f"{city}「{t['keyword']}」新增 {added}/{r.get('scanned', 0)}" + (f"（{r['note']}）" if r.get("note") else ""))
            risk = _risky(r) if not r.get("ok") or r.get("risk") else None
            if risk or r.get("risk"):
                if _is_login_only(r):
                    # 登录失效 ≠ 风控：只停本轮，不写冷却（2026-12-17 修）
                    run.say("未登录 BOSS：停止本轮搜索，请重新登录后再试（不记风控冷却）",
                            stage="风控", level="error")
                    return
                with get_pool().connection() as conn:
                    until = state.mark_risk(conn, "boss", risk or r.get("note") or "风控")
                run.say(f"BOSS 风控，冷却到 {until.astimezone(state.TZ):%H:%M}，停止搜索", stage="风控", level="error")
                return
            dry_words = dry_words + 1 if added == 0 else 0
            await _pause(3, 6)


async def _enrich(run: Run, items: list[dict]) -> int:
    run.say(f"补全 {min(len(items), run.budget.enrich)} 个岗位详情", stage="补全")
    done = 0
    for idx, it in enumerate(items[: run.budget.enrich], start=1):
        if run.budget.exhausted():
            break
        run.say(f"补全详情 {idx}/{min(len(items), run.budget.enrich)}（job#{it.get('job_id')}）…",
                stage=f"补全 · {idx}/{min(len(items), run.budget.enrich)}")
        r = await actions.call("boss_job_detail", {"url": it["url"]}, run_id=run.id, timeout=90)
        run.budget.used_boss += 1
        if _risky(r):
            if _is_login_only(r):
                run.say("未登录 BOSS：停止补全（不记风控冷却）", level="error")
                break
            with get_pool().connection() as conn:
                state.mark_risk(conn, "boss", _risky(r))
            run.say("补全时遇到验证/登录墙，停止", level="error")
            break
        if r.get("ok"):
            done += 1
        await _pause(2.5, 6)
    run.summary["enriched"] = done
    run.step("enrich", done=done, of=len(items))
    return done


async def _greet(run: Run) -> None:
    from ..autopilot import settings as ap_settings, store
    with get_pool().connection() as conn:
        eff = ap_settings.effective(conn)
        left = max(0, int(eff["daily_greet"]) - store.sent_today(conn))
        items = store.claim_greets(conn, min(left, run.budget.greets, 10)) if left else []
    if not items:
        run.step("greet", sent=0, note="额度用完或队列为空")
        return
    run.say(f"打招呼（{len(items)} 个）", stage="打招呼")
    stop = None
    remaining: list[int] = []
    for n, it in enumerate(items, start=1):
        if stop:
            # 2026-12-18 复核 P1-7：登录/验证码/额度中止时，剩余条目必须还回
            # pending —— 原来 report_greet('failed') 把它们打成终态，重新登录后
            # 这批岗位永远不会再发（enqueue_greet 又是 ON CONFLICT DO NOTHING）。
            remaining.append(it["id"])
            continue
        title = (it.get("title") or "")[:24]
        run.say(f"正在打招呼 {n}/{len(items)}：{title}…", stage=f"打招呼 · {title}")
        r = await actions.call("boss_greet", {"url": it["url"], "message": it["message"], "greet_id": it["id"],
                                              "retry": bool(it.get("retry"))},
                               run_id=run.id, timeout=120)
        run.budget.used_boss += 1
        status = "failed"
        err = r.get("error") or r.get("reason")
        if r.get("ok"):
            if r.get("partial"):
                # P1-6：只发出了平台默认招呼语，自定义话术没追上
                status = "partial"
                err = r.get("reason") or r.get("note") or "只发出平台默认招呼语"
            else:
                status = "skipped" if r.get("already") else "sent"
                err = r.get("note")
        elif err in ("login", "captcha", "quota"):
            stop = err
            remaining.append(it["id"])
            if err == "captcha":
                # 真正的风控（安全验证）→ 冷却 3 小时
                with get_pool().connection() as conn:
                    state.mark_risk(conn, "boss", "打招呼时 captcha")
            elif err == "login":
                # 未登录 ≠ 平台风控（2026-12-17 修）
                #   实测：greet 返回 login 也走 mark_risk → 冷却 3 小时；
                #   用户只是登录掉了，重新登录 1 分钟后就能继续，却被系统锁到半夜。
                #   所以 login 只停这一轮打招呼，不动 platform_health 的冷却。
                run.say("未登录 BOSS：请打开浏览器重新登录后再试（不记风控冷却）", level="error")
            run.say({"login": "未登录 BOSS", "captcha": "触发安全验证", "quota": "今日沟通次数已用完"}[err] + "，停止打招呼",
                    level="error")
        if status != "failed" or err not in ("login", "captcha", "quota"):
            with get_pool().connection() as conn:
                store.report_greet(conn, it["id"], status, err)
        if status == "sent":
            run.summary["greeted"] += 1
        elif status == "partial":
            run.summary["partial"] = run.summary.get("partial", 0) + 1
        await _pause(8, 20)
    if remaining:
        with get_pool().connection() as conn:
            n = store.release_greets(conn, remaining, f"本轮停止：{stop}")
        run.say(f"本轮停止：{stop}，剩余 {n} 个打招呼任务已放回队列（不记失败）", level="warn")
    run.step("greet", sent=run.summary["greeted"], partial=run.summary.get("partial", 0), stop=stop,
             released=len(remaining))


async def _handle_hr(run: Run) -> None:
    from ..autopilot import store
    with get_pool().connection() as conn:
        items = store.claim_hr_actions(conn)
    for act in items:     # 只有你点过「同意」的才会在这里（needs_user）
        r = await actions.call("boss_reply_hr", {"title": act.get("job_title"), "kind": act.get("kind"),
                                                 "reply": act.get("reply")}, run_id=run.id, timeout=120)
        with get_pool().connection() as conn:
            store.report_hr_action(conn, act["id"], bool(r.get("ok")), None if r.get("ok") else (r.get("error") or r.get("reason")))
        if r.get("ok"):
            run.summary["hr_done"] += 1
        await _pause(5, 10)
