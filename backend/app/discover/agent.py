"""DiscoverAgent 主管线：确定性遍历来源 → 抓取 → 解析 → 入库 → 汇总。

无自主循环、无多轮模型决策：来源清单在 discover_source 表里（用户配置），
每轮就是"逐个来源跑一遍既定流程"，出口是硬的——来源跑完或预算耗尽。
"agent 自主性"体现在它在没有人翻页的情况下覆盖 N 个站点，
不在模型即兴发挥上（这与 chat/agent.py 的架构判断一脉相承）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from ..config import settings
from ..db.pool import get_pool
from ..ingest.jd_pipeline import JdIngestError, ingest_jd_text
from .adapters import (
    ADAPTERS,
    Listing,
    detect_adapter,
    find_urgent,
    is_fresh,
    listing_digest_text,
)
from . import search as search_mod
from .fetcher import FetchError, Fetcher
from .search_discover import discover_companies

logger = logging.getLogger(__name__)

# 同一时刻只允许一轮发现（本地单用户；锁是防手抖双击，不是并发设计）
_round_lock = asyncio.Lock()

# 单源单轮入库上限：防止某一个大站把整轮名额吃光
_PER_SOURCE_CAP = 12


async def _step(notify, label: str) -> None:
    if notify is not None:
        try:
            await notify(label)
        except Exception:  # noqa: BLE001 - 进度推送失败不影响主流程
            pass


def _pick_city(sources: list[dict]) -> str:
    """决定搜索用哪个城市。

    优先取求职偏好里的第一个城市 —— 那是用户明确表达过的意愿。
    没有偏好时退回第一个来源的备注/名称里出现的城市（尽力而为）。
    """
    try:
        from ..db.pool import get_pool
        from ..memory import profile_repo

        with get_pool().connection() as conn:
            prof = profile_repo.get_flat_profile(conn)
        cities = prof.get("cities") or []
        if isinstance(cities, list) and cities:
            return str(cities[0])
    except Exception:  # noqa: BLE001 - 取不到就退回空
        logger.debug("读取偏好城市失败", exc_info=True)
    return ""


def _digest_for(l: Listing, fallback_org: str | None) -> str:
    """digest 原文。org_name 缺失时用来源名兜底（html 适配器的列表页通常不带公司名）。"""
    if not l.org_name and fallback_org:
        l.org_name = fallback_org
    return listing_digest_text(l)


def _load_sources(conn) -> list[dict]:
    rows = conn.execute(
        "SELECT id, company_key, name, url, adapter, note FROM discover_source"
        " WHERE enabled ORDER BY id"
    ).fetchall()
    return [
        {"id": int(r[0]), "company_key": r[1], "name": r[2],
         "url": r[3], "adapter": r[4] or "auto", "note": r[5]}
        for r in rows
    ]


async def run_round(trigger: str = "manual", notify=None) -> dict:
    """跑一轮发现。返回汇总 dict，全程落 discover_run 表（含失败原因）。

    失败形态：单来源失败记 failures 继续跑下一个；预算耗尽中途收尾；
    全部来源失败时 status=done 但 failures 说明原因——不抛异常，
    让调用方（SSE/对话）总能拿到一份"发生了什么"的完整交代。

    双层互斥：进程内 asyncio.Lock（chat SSE 与队列 worker 同进程）+
    Postgres advisory lock（P1.3 后独立 worker 进程与网页服务是两个进程，
    模块级锁管不到它们——pg_try_advisory_lock 补上跨进程防双跑）。
    advisory 连接整轮持有（1-2 分钟，池 max=4 可承受）。
    """
    if _round_lock.locked():
        raise RuntimeError("上一轮发现还在跑，等它结束再试")
    # 每轮开始前先收掉僵死记录：进程被杀时 _finish_run 不会执行，
    # 库里会留下永远是 running 的行（实测躺了 4 条，最早两个月前）
    try:
        reap_stale_runs()
    except Exception:  # noqa: BLE001 - 清理失败不该挡住这一轮
        logger.warning("清理僵死 discover_run 失败", exc_info=True)
    async with _round_lock:
        with get_pool().connection() as lock_conn:
            got = lock_conn.execute(
                "SELECT pg_try_advisory_lock(hashtext('discover_run'))"
            ).fetchone()[0]
            if not got:
                raise RuntimeError(
                    "另一个进程正在跑主动发现（跨进程互斥），等它结束再试"
                )
            try:
                return await _run_round_inner(trigger, notify)
            finally:
                lock_conn.execute("SELECT pg_advisory_unlock(hashtext('discover_run'))")
                lock_conn.commit()


async def _run_round_inner(trigger: str, notify) -> dict:
    started = time.monotonic()
    await _step(notify, "开始主动搜索官网岗位…")

    with get_pool().connection() as conn:
        sources = _load_sources(conn)
        run_row = conn.execute(
            "INSERT INTO discover_run (trigger) VALUES (%s) RETURNING id",
            (trigger,),
        ).fetchone()
        run_id = int(run_row[0])
        conn.commit()

    if not sources:
        summary = {
            "run_id": run_id, "sources_total": 0, "sources_ok": 0,
            "jobs_found": 0, "jobs_new": 0, "urgent_count": 0,
            "new_jobs": [], "per_source": [], "failures": [
                {"source": "（无来源）", "reason": "还没有配置任何官网来源，先在发现页添加招聘页 URL"}
            ],
            "elapsed_s": round(time.monotonic() - started, 1),
        }
        _finish_run(run_id, "done", summary)
        return summary

    summary: dict = {
        "run_id": run_id, "sources_total": len(sources), "sources_ok": 0,
        "jobs_found": 0, "jobs_new": 0, "urgent_count": 0,
        "new_jobs": [], "per_source": [], "failures": [],
    }
    budget_used_note = None

    async with Fetcher(budget=settings.discover_max_fetches) as fetcher:
        for src in sources:
            if fetcher.remaining <= 0:
                budget_used_note = f"抓取预算（{settings.discover_max_fetches} 次）耗尽，剩余来源本轮未扫"
                summary["failures"].append({"source": "（预算）", "reason": budget_used_note})
                break

            adapter = src["adapter"]
            if adapter == "auto":
                adapter = detect_adapter(src["url"])
                with get_pool().connection() as conn:
                    conn.execute("UPDATE discover_source SET adapter = %s WHERE id = %s",
                                 (adapter, src["id"]))
                    conn.commit()

            await _step(notify, f"扫描 {src['name']}（{adapter} 适配器）…")
            try:
                fetch = ADAPTERS.get(adapter)
                if fetch is None:
                    raise FetchError(f"未知适配器 {adapter}（来源配置有误）")
                listings, meta = await fetch(fetcher, src["url"])
            except FetchError as exc:
                summary["failures"].append({"source": src["name"], "reason": exc.message})
                _mark_source(conn := _conn(), src["id"], "failed", exc.message, 0)
                await _step(notify, f"{src['name']} 失败：{exc.message}")
                continue
            except Exception as exc:  # noqa: BLE001 - 解析层的意外错误不许炸掉整轮
                logger.exception("来源 %s 解析异常", src["name"])
                summary["failures"].append({"source": src["name"], "reason": f"解析异常：{exc}"})
                _mark_source(_conn(), src["id"], "failed", f"解析异常：{exc}", 0)
                continue

            # 预算与单源上限双闸：单源吃不光整轮，整轮也不被单站拖死
            capped = listings[:_PER_SOURCE_CAP]
            src_new = 0
            src_found = 0
            for l in capped:
                if fetcher.remaining <= 0 and l.url:
                    break
                digest = _digest_for(l, src["name"])
                try:
                    result = await ingest_jd_text(
                        source="careers",
                        raw_text=digest,
                        url=l.url,
                        source_job_id=l.source_job_id,
                        detail_level="digest",
                        org_name=l.org_name,
                    )
                except JdIngestError as exc:
                    summary["failures"].append(
                        {"source": src["name"], "listing": l.title, "reason": exc.message})
                    continue
                src_found += 1
                urgent = find_urgent(f"{l.title} {digest}")
                fresh = is_fresh(l.published_at)
                summary["jobs_found"] += 1
                if result["is_new"]:
                    src_new += 1
                    summary["jobs_new"] += 1
                    if urgent:
                        summary["urgent_count"] += 1
                    summary["new_jobs"].append({
                        "job_id": result["job_id"],
                        "title": l.title,
                        "company": l.org_name or src["name"],
                        "city": l.city,
                        "url": l.url,
                        "source": "careers",
                        "urgent": urgent,
                        "fresh": fresh,
                        "published_at": l.published_at,
                    })
            summary["per_source"].append({
                "source": src["name"], "adapter": adapter, "found": src_found,
                "new": src_new, "total_listed": len(listings),
                "listed_capped": len(capped) < len(listings),
            })
            _mark_source(_conn(), src["id"], "ok", None, src_found)
            summary["sources_ok"] += 1
            await _step(
                notify,
                f"{src['name']}：抓到 {src_found} 条（新增 {src_new}）"
                + (f"，站内共 {meta.get('total')} 条，本轮取前 {len(capped)}" if meta.get("total") else ""),
            )

    # ---- 搜索发现阶段（2026-12-14 新增）----
    # 为什么加这一步：原来的 discover 只能抓「用户手工录入的来源」，
    # 而用户的诉求是「发现新公司」——这两件事不一样。
    # 搜索（调 API）能找出城市里有哪些公司，抓取再去看它们在招什么。
    #
    # 分工：搜索不需要处理反爬（Provider 那边做完了），抓取才需要。
    #
    # 没配搜索 key 时不能只"静默跳过"（2026-12-15 改）
    #   用户的原话是「特别是主动搜索功能 你好好解决我是要你实现」。
    #   实测过：没有 key 时这一轮只能扫 4 个已录入的 Moka 官网来源，
    #   找不到任何新公司 —— 而界面上只说"未配置搜索"，用户不知道还能怎么办。
    #   实际上还有一条路：浏览器扩展的「一键发现」（用真实登录态在
    #   BOSS/猎聘/智联的搜索页里换词翻页）。这条路不花钱、不需要 key，
    #   而且是唯一能覆盖这三个平台的方式。
    #   所以这里显式把替代路径写进 summary，让界面能直接告诉用户点哪里。
    if not search_mod.available():
        summary["search_note"] = (
            "没配搜索 API key，本轮只扫了已录入的官网来源。"
            "要覆盖 BOSS/猎聘/智联的岗位，装浏览器扩展后点「一键发现」——"
            "它用你的登录态在平台上换词搜索，不需要 API key。"
        )
        summary["search_alternative"] = "extension_discover"
    if search_mod.available() and fetcher.remaining > 0:
        await _step(notify, "搜索新公司…")
        try:
            found = await discover_companies(
                city=_pick_city(sources),
                direction="",
                max_companies=settings.search_max_queries,
            )
            summary["search_note"] = found.get("note")
            summary["search_candidates"] = len(found.get("candidates") or [])
            summary["failures"].extend(found.get("failures") or [])

            for cand in found.get("candidates") or []:
                if fetcher.remaining <= 0:
                    summary["failures"].append(
                        {"source": cand["company"], "reason": "抓取预算耗尽，本轮未扫"}
                    )
                    break
                await _step(notify, f"抓取搜索发现：{cand['company']}")
                # 动态来源：adapter 自动探测，不写入 discover_source 表
                adapter = detect_adapter(cand["url"])
                fetch = ADAPTERS.get(adapter)
                if fetch is None:
                    summary["failures"].append(
                        {"source": cand["company"], "reason": f"不支持的站点类型（{adapter}）"}
                    )
                    continue
                try:
                    listings, meta = await fetch(fetcher, cand["url"])
                except FetchError as exc:
                    summary["failures"].append(
                        {"source": cand["company"], "reason": exc.message}
                    )
                    continue
                except Exception as exc:  # noqa: BLE001
                    logger.exception("搜索来源 %s 解析异常", cand["company"])
                    summary["failures"].append(
                        {"source": cand["company"], "reason": f"解析异常：{exc}"}
                    )
                    continue

                capped = listings[:_PER_SOURCE_CAP]
                src_new = src_found = 0
                for l in capped:
                    if fetcher.remaining <= 0 and l.url:
                        break
                    digest = _digest_for(l, cand["company"])
                    try:
                        result = await ingest_jd_text(
                            source="careers",
                            raw_text=digest,
                            url=l.url,
                            source_job_id=l.source_job_id,
                            detail_level="digest",
                            org_name=l.org_name or cand["company"],
                        )
                    except JdIngestError as exc:
                        summary["failures"].append(
                            {"source": cand["company"], "listing": l.title, "reason": exc.message}
                        )
                        continue
                    src_found += 1
                    urgent = find_urgent(f"{l.title} {digest}")
                    fresh = is_fresh(l.published_at)
                    summary["jobs_found"] += 1
                    if result["is_new"]:
                        src_new += 1
                        summary["jobs_new"] += 1
                        if urgent:
                            summary["urgent_count"] += 1
                        summary["new_jobs"].append({
                            "job_id": result["job_id"],
                            "title": l.title,
                            "company": l.org_name or cand["company"],
                            "city": l.city,
                            "url": l.url,
                            "source": "careers",
                            "urgent": urgent,
                            "fresh": fresh,
                            "published_at": l.published_at,
                        })
                summary["per_source"].append({
                    "source": cand["company"] + "（搜索发现）",
                    "adapter": adapter,
                    "found": src_found,
                    "new": src_new,
                    "total_listed": len(listings),
                    "listed_capped": len(capped) < len(listings),
                })
                await _step(
                    notify,
                    f"{cand['company']}：抓到 {src_found} 条（新增 {src_new}）",
                )
        except Exception as exc:  # noqa: BLE001 - 搜索阶段失败不许炸掉整轮
            logger.exception("搜索发现阶段失败")
            summary["failures"].append({"source": "搜索发现", "reason": f"{type(exc).__name__}: {exc}"})

    summary["elapsed_s"] = round(time.monotonic() - started, 1)
    if budget_used_note:
        summary["budget_note"] = budget_used_note
    _finish_run(run_id, "done", summary)
    await _step(notify, f"本轮完成：新增 {summary['jobs_new']} 个岗位，用时 {summary['elapsed_s']}s")
    return summary


def _conn():
    """每个小步骤独立取连接：来源之间的状态落库互相独立，一段失败不连坐。"""
    return get_pool().connection()


def _mark_source(cm, source_id: int, status: str, error: str | None, found: int) -> None:
    """来源状态落库。cm 是 pool.connection() 上下文管理器。"""
    with cm as conn:
        conn.execute(
            "UPDATE discover_source SET last_run_at = now(), last_status = %s,"
            " last_error = %s, last_found = %s WHERE id = %s",
            (status, error, found, source_id),
        )
        conn.commit()


def reap_stale_runs(max_age_minutes: int = 30) -> int:
    """把僵死的 running 记录收尾（2026-12-15 实测发现的问题）。

    为什么需要
        `_finish_run` 只在正常路径被调用。进程被杀（Ctrl+C、崩溃、重启）
        时它不会执行，于是 discover_run 里留下永远是 running 的行 ——
        实测库里躺着 4 条，最早一条是 2026-11-08，两个多月前。
        后果不只是难看：`_load_sources` 之后的状态判断、以及界面上
        「最近一轮」的展示都会拿到一条永远"进行中"的记录。

    做法：启动时按 started_at 判断 —— 超过 max_age_minutes 且仍是 running
    的，标记为 failed 并写明原因。阈值取 30 分钟：单轮预算
    （discover_max_fetches）撑不到这个时长，超过就一定是僵死的。
    """
    with _conn() as conn:
        cur = conn.execute(
            "UPDATE discover_run SET status = 'failed', finished_at = now(),"
            " summary = coalesce(summary, '{}'::jsonb) || %s::jsonb"
            " WHERE status = 'running'"
            "   AND started_at < now() - (%s || ' minutes')::interval"
            " RETURNING id",
            (json.dumps({"reaped": True,
                         "reason": f"进程中断后遗留在 running 状态超过 {max_age_minutes} 分钟"}),
             str(max_age_minutes)),
        )
        ids = [int(r[0]) for r in cur.fetchall()]
        conn.commit()
    if ids:
        logger.warning("清理僵死的 discover_run：%s", ids)
    return len(ids)


def _finish_run(run_id: int, status: str, summary: dict) -> None:
    with _conn() as conn:
        conn.execute(
            "UPDATE discover_run SET finished_at = now(), status = %s,"
            " sources_checked = %s, jobs_found = %s, jobs_new = %s,"
            " urgent_count = %s, summary = %s, elapsed_ms = %s"
            " WHERE id = %s",
            (
                status,
                summary.get("sources_total", 0),
                summary.get("jobs_found", 0),
                summary.get("jobs_new", 0),
                summary.get("urgent_count", 0),
                json.dumps(summary, ensure_ascii=False, default=str),
                int(summary.get("elapsed_s", 0) * 1000),
                run_id,
            ),
        )
        conn.commit()


def format_reply(summary: dict) -> str:
    """把汇总写成对话回复。模板，不用模型——数字本身就是内容。"""
    total = summary.get("sources_total", 0)
    ok = summary.get("sources_ok", 0)
    new = summary.get("jobs_new", 0)
    urgent = summary.get("urgent_count", 0)
    if total == 0:
        return "还没有配置官网来源。先到「发现」页的「主动搜索」面板添加公司招聘页地址，再让我去搜。"
    lines = [f"主动搜了 {ok}/{total} 个官网招聘源：发现 {new} 个新岗位"
             + (f"，其中 {urgent} 个带急招信号" if urgent else "") + "。"]
    for j in summary.get("new_jobs", [])[:6]:
        mark = "【急招】" if j.get("urgent") else ("【新】" if j.get("fresh") else "")
        city = j.get("city") or "城市未标注"
        lines.append(f"- {mark}{j['title']}（{j.get('company') or ''}，{city}）")
    more = len(summary.get("new_jobs", [])) - 6
    if more > 0:
        lines.append(f"…另有 {more} 个新岗位")
    fails = summary.get("failures") or []
    if fails:
        lines.append("没扫成的来源：" + "；".join(
            f"{f.get('source')}（{f.get('reason')}）" for f in fails[:3]
        ))
    lines.append("每条的「能不能投」判定和雷达页同口径，到「发现」页看卡片即可。")
    return "\n".join(lines)
