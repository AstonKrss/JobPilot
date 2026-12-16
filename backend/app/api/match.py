"""匹配接口。

当前偏好（是否接受外包/异地等）尚未持久化，用请求参数临时传入，
默认值取最宽松的合法组合。偏好表属于 M2 后半段，加在这里会让匹配逻辑
先被一个还没定下来的表单结构绑住。
"""

from __future__ import annotations

import hashlib
import json
import logging
import time

from fastapi import APIRouter, HTTPException

from ..config import settings
from ..db import match_repo, repo
from ..db.pool import get_pool
from ..match.engine import Decision, rank, reject_summary
from ..match.relax import compute_relaxations, narrate
from ..match.semantic_judge import align_skills

logger = logging.getLogger(__name__)

# 返回结构一变就 bump，旧缓存自动失效（当前：L0-L3 分层，score 改为按完整度分档）
CACHE_VERSION = "v4"
router = APIRouter(prefix="/api", tags=["match"])


def _filter_items(
    payload: dict, include_rejected: bool, job_id: int | None = None
) -> dict:
    """按开关与岗位过滤视图。缓存里永远是全量，视图在这里生成。

    counts 保持全量 —— 顶部那三个数字本来就是"一共有多少通过/待确认/否决"，
    跟着过滤会变成 0，反而让人以为没有否决项。

    job_id 是工作台用的：只要这一个岗位的结论，其余的都不要。
    """
    out = payload
    if not include_rejected:
        out = {**out, "items": [i for i in out.get("items", []) if i.get("decision") != "reject"]}
    if job_id is not None:
        out = {**out, "items": [i for i in out["items"] if i.get("job_id") == job_id]}
    return out


def _cond_hash(prefs: dict, profile: dict) -> str:
    """缓存键：筛选条件 + 简历画像 + 返回结构版本。

    画像内容进哈希，是为了让"简历重新解析过"自动失效；
    版本号进哈希，是为了让"返回结构改过"也自动失效 —— 否则改完得分逻辑，
    用户还是会看到旧结构（缺 confidence 字段）的缓存，等于没改。
    """
    raw = json.dumps(
        {"v": CACHE_VERSION, "prefs": prefs, "profile": profile},
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


async def _semantic_alignment(
    resume_profile: dict, jobs: list[dict], prefs: dict | None = None
) -> dict:
    """语义判定：向量召回候选对，模型逐对裁定。

    一次匹配请求只做一次批量调用（约 ¥0.003）。任何失败都退化为纯规则匹配，
    不影响主流程。

    prefs 必须传：语义层的候选池要按**同一套**硬约束预检过滤，
    否则预检毙掉的岗位和 rank 实际会毙的岗位不是同一批。
    """
    if not settings.enable_semantic:
        return {}
    try:
        return await align_skills(resume_profile, jobs, prefs=prefs)
    except Exception as exc:  # noqa: BLE001
        logger.warning("语义判定失败，本次仅用规则匹配：%s", exc)
        return {}


def _prefs(
    accept_relocation: bool,
    accept_outsourcing: bool,
    accept_internship: bool | None,
    accept_parttime: bool | None,
    target_cities: str,
) -> dict:
    return {
        "accept_relocation": accept_relocation,
        "accept_outsourcing": accept_outsourcing,
        # None = 调用方没表态，由 _fill_stage_defaults 按求职阶段补
        "accept_internship": accept_internship,
        "accept_parttime": accept_parttime,
        # 逗号分隔的期望城市。为空时城市判定回退到简历推断的当前城市
        "target_cities": [c.strip() for c in target_cities.split(",") if c.strip()],
    }


def _fill_stage_defaults(prefs: dict, conn) -> dict:
    """把「调用方没表态」的实习开关，按用户求职阶段补上。

    为什么必须有这一步（2026-12-14 实测的矛盾）
        雷达算的是 `accept_internship = (stage != "campus")`，
        匹配接口这边是 `accept_internship: bool = False` —— **两处默认相反**。
        用户的求职偏好是「实习阶段」，于是同一个岗位：
          发现页 → 达标（实习岗是加分项）
          工作台 → 「这是实习岗位，你已设置只找全职」
        用户按哪一页行动都可能错，而偏好里根本没设置过"只找全职"。
        现在两处都从 stage 推，只有调用方显式传值时才覆盖。
    """
    if prefs.get("accept_internship") is not None and prefs.get("accept_parttime") is not None:
        return prefs

    stage = "internship"
    try:
        from .radar import _load_pref  # 与雷达同源，不另立一份配置

        stage = (_load_pref(conn) or {}).get("stage") or "internship"
    except Exception:  # 偏好读不到就按实习阶段：这是本项目的主要用户
        logger.warning("读取求职偏好失败，实习开关按 internship 处理", exc_info=True)

    if prefs.get("accept_internship") is None:
        prefs["accept_internship"] = stage != "campus"
    if prefs.get("accept_parttime") is None:
        prefs["accept_parttime"] = False
    return prefs


def _fill_profile_cities(prefs: dict, conn) -> dict:
    """期望城市为空时，用求职偏好里的城市补上。

    为什么（2026-12-14 实测）
        雷达页显示「城市：深圳、广州」，匹配页却报「你尚未设置期望城市、
        简历中也未识别出城市」。同一份偏好，两个页面一个读一个不读。
        结果是匹配把大量外市岗位判成 confirm/reject，用户以为工具不准。

    只在调用方没传 target_cities 时补，界面上手填的城市优先。
    """
    if prefs.get("target_cities"):
        return prefs
    try:
        from .radar import _load_pref

        cities = (_load_pref(conn) or {}).get("cities") or []
        cities = [str(c).strip() for c in cities if str(c).strip()]
        if cities:
            prefs["target_cities"] = cities
            prefs["_cities_source"] = "profile"
    except Exception:
        logger.warning("读取求职偏好的城市失败", exc_info=True)
    return prefs


@router.get("/resumes/{resume_id}/matches")
async def list_matches(
    resume_id: int,
    include_rejected: bool = False,
    accept_relocation: bool = False,
    accept_outsourcing: bool = True,
    # None = 前端没表态，按求职阶段推（实习阶段接受实习）。
    # 原来这里写死 False，与雷达的 stage 推导相反，导致同一岗位结论打架。
    accept_internship: bool | None = None,
    accept_parttime: bool | None = None,
    target_cities: str = "",
    force: bool = False,
    # 工作台只需要单个岗位的结论。全量算完有缓存，这里只做展示层过滤，
    # 不为它单开一条计算路径
    job_id: int | None = None,
) -> dict:
    """返回该简历与全部在库岗位的匹配结果。

    include_rejected 默认关闭：列表页只该看到有意义的候选。
    但否决结果不会丢 —— 打开这个开关就是完整的「为什么不匹配」清单，
    这是求职者最需要的部分之一。

    target_cities 为逗号分隔的期望城市（如「北京,杭州」）。
    不传时城市判定回退到简历推断的当前城市，并在解释里标明这是推断结果。

    force=true 跳过缓存强制重算。缓存键是「简历画像 + 筛选条件 + 岗位库版本」，
    三者任一变化都会自然失效，所以默认走缓存不会拿到过期结论。
    """
    started = time.monotonic()
    with get_pool().connection() as conn:
        prefs = _fill_profile_cities(
            _fill_stage_defaults(
                _prefs(
                    accept_relocation, accept_outsourcing,
                    accept_internship, accept_parttime, target_cities,
                ),
                conn,
            ),
            conn,
        )
        profile = match_repo.get_current_profile(conn, resume_id)
        if profile is None:
            # 先分清「简历不存在」（404）和「还没解析出画像」（409）
            if not repo.resume_exists(conn, resume_id):
                raise HTTPException(status_code=404, detail="简历不存在")
            raise HTTPException(
                status_code=409,
                detail="该简历尚无可用画像，请等待解析完成或先调用 reparse",
            )
        jobs = match_repo.list_current_job_profiles(conn)
        job_version = match_repo.get_job_library_version(conn)
        cond_hash = _cond_hash(prefs, profile)
        cached = None if force else match_repo.get_match_cache(
            conn, resume_id, cond_hash, job_version
        )

    if cached is not None:
        payload, created_at = cached
        logger.info("匹配命中缓存 resume=%s 版本=%s", resume_id, job_version)
        return {
            **_filter_items(payload, include_rejected, job_id),
            "cached": True,
            "cached_at": created_at.isoformat() if created_at else None,
            "elapsed_ms": int((time.monotonic() - started) * 1000),
        }

    if not jobs:
        return {
            "resume_id": resume_id,
            "total_jobs": 0,
            "counts": {},
            "reject_breakdown": {},
            "items": [],
            "note": "库中还没有岗位，请先通过 /api/jobs/ingest 导入 JD",
        }

    semantic = await _semantic_alignment(profile, jobs, prefs)
    results = rank(profile, jobs, prefs, semantic)
    counts: dict[str, int] = {}
    for result in results:
        counts[result.decision.value] = counts.get(result.decision.value, 0) + 1

    # 岗位完整度单独成表：MatchResult 是纯匹配产物，不该再掺进数据来源信息
    job_levels = {j["job_id"]: j.get("detail_level", "unknown") for j in jobs}
    # 完整岗位信息映射：city / url / salary 这些字段 MatchResult 里没有
    # （引擎只关心决策），但前端必须能显示 —— 否则"能投"列表里
    # 全是「城市未知」，用户不知道投给谁、也没有可点的链接。
    # 实测（2026-12-15）：A 的 5 个 pass 里 5 个 city=None、3 个 company=None，
    # 而数据库里这些值都是有的 —— 就是这一行没序列化。
    job_meta = {j["job_id"]: j for j in jobs}

    items = []
    for result in results:
        # 全量构造，不在这里按 include_rejected 裁剪。
        # 否则缓存里存的就是"过滤过的视图"，换个开关就得重算一遍 ——
        # 实测就是这个 bug：include_rejected 从 true 切到 false 仍命中了旧结果
        items.append(
            {
                "job_id": result.job_id,
                "title": result.title,
                "company": result.company or (job_meta.get(result.job_id) or {}).get("company"),
                # city / url / salary 从岗位原始数据补 ——
                # MatchResult 承载决策，不承载展示字段
                "city": (job_meta.get(result.job_id) or {}).get("city"),
                "url": (job_meta.get(result.job_id) or {}).get("url"),
                "salary_raw": (job_meta.get(result.job_id) or {}).get("salary_raw"),
                "decision": result.decision.value,
                # 完整度不足 60% 的岗位不给分：字段缺一半，算出来的数字是噪音，
                # 展示它比不展示更糟——用户会拿它当依据
                "score": result.display_score,
                "confidence": result.confidence,
                "info_missing": result.info_missing,
                "score_note": None if result.confidence >= 0.6 else "岗位信息不完整，未评分",
                "detail_level": job_levels.get(result.job_id, "unknown"),
                "reasons": result.reasons,
                "missed_skills": result.missed_skills,
                "skill_must_count": result.skill_must_count,
                "skill_hit_count": result.skill_hit_count,
                "checks": [
                    {
                        "rule": c.rule,
                        "label": c.label,
                        "decision": c.decision.value,
                        "detail": c.detail,
                        "jd_evidence": c.jd_evidence,
                    }
                    for c in result.checks
                ],
            }
        )

    logger.info(
        "匹配完成 resume=%s 岗位=%d 通过=%d 待确认=%d 否决=%d",
        resume_id,
        len(results),
        counts.get("pass", 0),
        counts.get("confirm", 0),
        counts.get("reject", 0),
    )
    payload = {
        "resume_id": resume_id,
        "total_jobs": len(results),
        "counts": counts,
        "reject_breakdown": reject_summary(results),
        "items": items,
    }
    elapsed_ms = int((time.monotonic() - started) * 1000)
    with get_pool().connection() as conn:
        match_repo.save_match_cache(
            conn, resume_id, cond_hash, job_version, payload, elapsed_ms
        )
    return {
        **_filter_items(payload, include_rejected, job_id),
        "cached": False,
        "elapsed_ms": elapsed_ms,
    }


@router.get("/resumes/{resume_id}/job-scores")
async def list_job_scores(
    resume_id: int,
    accept_relocation: bool = False,
    accept_outsourcing: bool = True,
    # None = 前端没表态，按求职阶段推（实习阶段接受实习）。
    # 原来这里写死 False，与雷达的 stage 推导相反，导致同一岗位结论打架。
    accept_internship: bool | None = None,
    accept_parttime: bool | None = None,
    target_cities: str = "",
) -> dict:
    """给岗位库排序用的轻量分数表：只要 job_id / 决策 / 分数。

    为什么不复用 /matches：那里每条都带完整 reasons 与 checks，
    几十个岗位乘上十几条解释，对"只想按分数排个序"的场景是浪费。
    这里的计算完全是本地规则，不调用模型，所以可以随选简历即时刷新。
    """
    prefs = _prefs(
        accept_relocation, accept_outsourcing, accept_internship, accept_parttime, target_cities
    )
    with get_pool().connection() as conn:
        prefs = _fill_profile_cities(_fill_stage_defaults(prefs, conn), conn)
        profile = match_repo.get_current_profile(conn, resume_id)
        if profile is None:
            if not repo.resume_exists(conn, resume_id):
                raise HTTPException(status_code=404, detail="简历不存在")
            raise HTTPException(status_code=409, detail="这份简历还没有可用的画像，先等解析完成")
        jobs = match_repo.list_current_job_profiles(conn)

    results = rank(profile, jobs, prefs)
    return {
        "resume_id": resume_id,
        "total": len(results),
        "items": [
            {
                "job_id": r.job_id,
                "decision": r.decision.value,
                "score": r.score,
                "detail_level": r.detail_level,
            }
            for r in results
        ],
    }


@router.post("/resumes/{resume_id}/relaxations")
async def list_relaxations(
    resume_id: int,
    accept_relocation: bool = False,
    accept_outsourcing: bool = True,
    # None = 前端没表态，按求职阶段推（实习阶段接受实习）。
    # 原来这里写死 False，与雷达的 stage 推导相反，导致同一岗位结论打架。
    accept_internship: bool | None = None,
    accept_parttime: bool | None = None,
    target_cities: str = "",
) -> dict:
    """放宽探索：硬约束全线不满足时，给出"放宽哪一条能通"的地图。

    放宽后的结果由规则算（可复现），人话建议由模型写。
    这里不改变正式匹配的判定口径 —— 正式匹配仍然按原规则否决。
    """
    prefs = _prefs(
        accept_relocation, accept_outsourcing, accept_internship, accept_parttime, target_cities
    )
    with get_pool().connection() as conn:
        prefs = _fill_profile_cities(_fill_stage_defaults(prefs, conn), conn)
        profile = match_repo.get_current_profile(conn, resume_id)
        if profile is None:
            if not repo.resume_exists(conn, resume_id):
                raise HTTPException(status_code=404, detail="简历不存在")
            raise HTTPException(status_code=409, detail="这份简历还没有可用的画像，先等解析完成")
        jobs = match_repo.list_current_job_profiles(conn)

    # 与 /matches 使用同一套语义技能判定，保证 base 与匹配页 counts 同口径
    semantic = await _semantic_alignment(profile, jobs, prefs)
    report = compute_relaxations(profile, jobs, prefs, semantic)
    report["advice"] = await narrate(report)
    report["resume_id"] = resume_id
    logger.info(
        "放宽探索 resume=%s 通过 %s→各维度 %s",
        resume_id,
        report["base"]["pass"],
        {v["dimension"]: v["pass_count"] for v in report["variants"]},
    )
    return report
