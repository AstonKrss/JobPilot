"""语义判定：由模型逐条裁定"到底有没有这项能力"。

这一层为什么存在
    规则层的技能匹配是字面的（Java 精确匹配、中文子串）。它能挡住
    「Java 命中 JavaScript」这类误判，但挡不住另一种错误：**换了个说法**。
    用户实测质疑的原话：

        「我需要真正agent帮忙提高效率的 不是什么全是算法正则匹配
          请问我做web开发学那么多 我不会web测试？ 正常来说肯定多多少少会一些吧」

    他是对的：简历写「使用 pytest、k6 进行测试」，JD 要求「自动化测试经验」——
    规则判未命中，但任何一个招聘方都会认为这是具备的。
    这类"能力描述了同一件事、字面却对不上"的判定，只能交给模型。

分工
    规则先判（快、可解释、零成本）。规则判为**未命中**的必备技能才进这一层：
    模型看着候选人的全部简历证据，逐条回答"具备吗、哪句证据证明"。
    判为具备的，把该技能在该岗位上升级为命中 —— 面试时能指着那句证据说。

成本
    按**技能**批量判定（一个 prompt 判几十条要求），不是每个 (岗位,技能) 调一次。
    实测 30 条要求 ≈ 7 秒。

2026-12-15 端到端实测暴露并修掉的三个结构性问题
    用户看到「够不着的：自动化测试经验 / 数据处理和分析能力 / Golang /
    JavaScript / HTTP API / 数据结构与算法 …」，而这 9 项里**有 8 项
    从来没送进模型**。这一层写着"逐对裁定"，实际只覆盖了 10% 的候选：

    1. **前置向量召回是新的漏判源**
       原设计是「向量召回的 top-2 证据 → 模型裁定」。但 bge-small 在
       "这条证据有没有体现这项能力"上没有区分度（本项目早已写下这个结论），
       实测「HTTP API」召回到的是 ApiFox(0.75)、Nginx(0.67)，
       而真正能证明的「MCP Tools 封装」「SpringBoot 后端」排在 10 名之后。
       于是语义层本来是为补规则的漏判，却因前置召回又引入了新漏判。
       → 简历证据总量很小（实测 67 条），全塞给模型更准也更便宜：
         模型只需输出"哪几条证据支持"，输出量比逐对判少一个数量级。

    2. **判定单元错位 + 截断**
       原来按「技能 × 岗位」展开（191 个岗位 → 408 个组合），
       而一个判定只取决于 (技能文本, 证据文本)。同一个技能被 8 个岗位要求
       就占 8 个格子，再被 MAX_PAIRS=40 按相似度截断 —— 中低分的技能永远排不进来。
       → 改成按**技能**判定，结论回填到所有要求该技能的岗位，不截断。

    3. **候选池混入已死岗位**
       191 个岗位里 129 个已被学历/城市/年限/性质否决。它们的技能要求
       仍然占着判定预算。
       → 只把「非技能硬约束已通过」的岗位送进这一层（实测 191 → 62）。
         已因学历不符出局的岗位，技能判得再准也改变不了结论。

    顺带修的误杀：C++ vs C++17 被判成"同领域不同技术"直接跳过，
    于是一个真的会 C++17 的人在这条要求上判未命中。
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Awaitable, Callable

from ..config import settings
from ..llm.deepseek import chat_json, parse_json_object
from .rules import Decision, evaluate_hard_constraints
from .semantic import build_evidence_items, recall_pairs
from .skills import skill_hit, skill_tokens

logger = logging.getLogger(__name__)

# 英文技术词（Kafka、Spring、SQLAlchemy…）
_LATIN = re.compile(r"[A-Za-z][A-Za-z0-9+#._-]*")

# 「短名 + 版本号」：C++ → C++17、Python → Python3。
# 与 skills._VERSION_SUFFIX 同一判据（这里复制一份，避免 skills 依赖本模块）
_VERSION_SUFFIX = re.compile(r"[ .\-_]*[vV]?[0-9][0-9.]*$")


def _tech_tokens(text: str) -> set[str]:
    return {t.lower() for t in _LATIN.findall(text or "") if len(t) >= 2}


def _version_related(a: str, b: str) -> bool:
    """C++ / C++17、Python / Python3 是否只是版本号不同。"""
    if a == b or not a or not b:
        return False
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    if not long_.startswith(short):
        return False
    return bool(_VERSION_SUFFIX.fullmatch(long_[len(short):]))


def _both_latin_disjoint(a: str, b: str) -> bool:
    """两边都含英文技术词、且这些词一个都不重合。

    这类配对是"同领域不同技术"（Oracle vs MySQL、SpringCloud vs Spring Boot），
    判定结果几乎必然是 false，送给模型只是浪费 token 和稀释注意力。
    反过来，只要有一边不含英文词（例如要求写"高并发系统设计经验"，
    证据写"支撑日均三千万笔交易"），就保留给模型判 —— 那才是真正需要理解的场景。

    **版本号不算不相交**（2026-12-15 修）
        实测「C++」vs「C++17」被判成同领域不同技术而跳过，
        于是一个会 C++17 的人在这条要求上判未命中。

    注意：主路径已不再用它做门槛（见模块 docstring 第 1 条），
    只在证据量过大需要降级到向量召回时使用。
    """
    ta, tb = _tech_tokens(a), _tech_tokens(b)
    if not ta or not tb:
        return False
    if ta & tb:
        return False
    # 只要有一对 token 只是版本号不同，就不是"不同技术"
    for x in ta:
        for y in tb:
            if _version_related(x, y):
                return False
    return True


# 每条 JD 要求最多召回几条证据（**只在降级路径**用）
TOP_K = 2
# 相似度下限（**只在降级路径**用）
RECALL_FLOOR = 0.40
# 一批判多少条「技能要求」。实测 30 条 ≈ 7 秒；
# 批太大时模型容易漏项（实测 141 条一次判会截断输出）
SKILLS_PER_BATCH = 25
# 同时在跑的批数。
# 实测 4 并发会触发网关限流（一个请求卡了 80 秒，反而比串行慢），
# 2 并发稳定 —— 这是权衡后的值，不是拍脑袋：语义判定在匹配路径上是
# 用户要等的同步步骤，串行 6 批 ≈ 42 秒，2 并发 ≈ 21 秒。
BATCH_CONCURRENCY = 2
# 证据条数超过这个值时退回"向量召回 top-k"（控制 prompt 长度）。
# 实测简历 67 条证据 ≈ 2300 字符，远低于阈值；
# 只有极长的简历（上百条项目要点）才会触发。
MAX_EVIDENCE_FULL = 160
# 一次匹配最多判多少条技能要求（安全上限，防异常数据无限调用）
MAX_SKILLS = 400

BATCH_PROMPT = """你是技能匹配裁定器。给定候选人的全部简历证据，以及若干条「岗位要求」，
逐条判断候选人是否具备该能力；具备时指出**哪些证据**证明了它。

判定口径（必须严格）：
1. 证据必须真的体现了该能力。仅仅相关、仅仅同一领域，不算具备。
2. 证据里出现的技能名/工具名与要求指的是同一技术即算具备。
   版本号不同算同一技术（C++17 具备 C++、Python3 具备 Python）。
3. 只是"用过 / 了解 / 参与"不算具备；要有实际使用或产出的痕迹。
4. **能力类要求看实质，不看字面**——JD 常把技能写成能力描述，不要因为
   证据里没出现要求的原词就判否，要看它有没有体现"做这件事的能力"：
   · 「自动化测试经验」←「使用 pytest、k6 进行测试」→ 具备
   · 「数据处理和分析能力」←「SQL 聚合统计」「解析 18 万条记录」→ 具备
   · 「具备良好的编码习惯，能够独立完成模块开发」← 有完整项目经历 → 具备
   · 「至少熟悉一种主流前端框架（React / Vue / Angular）」← 出现其中任意一个 → 具备
   · 「HTTP API」←「设计工具参数 Schema、封装接口」「SpringBoot 后端」→ 具备
5. 拿不准一律判 false，宁可漏判不可误判。

**必须为每一条要求都给出一条结论**，顺序与给定要求一致，不要遗漏、不要合并。

输出 JSON 对象，不要任何解释文字或 Markdown 代码块：
{"results":[{"skill":"要求原文（逐字抄）","equivalent":true 或 false,
 "evidence":["支持它的证据原文（逐字抄自给定证据，最多 2 条）"],"reason":"一句话理由"}]}"""


def _resume_tokens(resume_profile: dict) -> set[str]:
    out: set[str] = set()
    for skill in resume_profile.get("skills") or []:
        name = skill if isinstance(skill, str) else skill.get("name")
        if name:
            out |= skill_tokens(name)
    return out


def _viable_jobs(
    resume_profile: dict, jobs: list[dict], prefs: dict | None = None
) -> list[dict]:
    """非技能硬约束已通过的岗位。

    为什么要在语义判定之前先过滤（2026-12-15 实测）
        191 个岗位里 129 个已被学历/城市/年限/性质否决。它们的技能要求
        仍然进候选池、占用判定预算，把真正有机会的岗位挤出去。
        语义判定是"补上规则判不出的命中"，对象应该是**还有机会被判通过**的岗位 ——
        已经因学历不符而否决的岗位，技能判得再准也改变不了结论。

    技能规则本身（check_must_skills）故意不在这过滤里：那正是语义判定要改写的部分。

    prefs 必须和后续 rank() 用**同一份**（2026-12-15 修）
        预检用空 prefs，城市/性质会走不同的默认分支（简历推断城市 vs 期望城市），
        于是"预检认为该毙的岗位"和"rank 实际会毙的岗位"不是同一批 ——
        候选池要么漏掉本该救回来的岗位，要么把注定出局的又算了进来。
    """
    out: list[dict] = []
    for job in jobs:
        try:
            checks = evaluate_hard_constraints(resume_profile, job, prefs or {}, {})
        except Exception:  # noqa: BLE001 - 单条异常不该拖垮整批
            logger.debug("硬约束预检失败，保守保留岗位 %s", job.get("job_id"), exc_info=True)
            out.append(job)
            continue
        blocked = [
            c for c in checks
            if c.decision is Decision.REJECT and c.rule != "must_skills"
        ]
        if not blocked:
            out.append(job)
    return out


def _missed_skills(resume_profile: dict, jobs: list[dict]) -> dict[str, list[int]]:
    """{规则判为未命中的必备技能: [要求它的岗位 id...]}。

    按技能聚合而不是按 (技能, 岗位) 展开 —— 判定只取决于技能文本本身，
    展开成组合只会让同一个技能被重复判 N 次。
    """
    resume_tokens = _resume_tokens(resume_profile)
    out: dict[str, list[int]] = {}
    for job in jobs:
        for skill in job.get("must_have_skills") or []:
            if skill_hit(resume_tokens, skill):
                continue
            out.setdefault(skill, []).append(int(job.get("job_id") or 0))
    return out


def _fallback_pairs(
    resume_profile: dict, missed: dict[str, list[int]], evidence_items: list[str]
) -> dict[str, list[str]]:
    """证据量过大时的降级路径：向量召回 top-k 条候选证据。

    只在 MAX_EVIDENCE_FULL 被突破时用。相似度绝对值不可信（见 semantic.py
    的实测数据），它的作用只是把候选范围缩小到能塞进 prompt。
    """
    recalled = recall_pairs(
        evidence_items, list(missed.keys()), top_k=TOP_K, floor=RECALL_FLOOR
    )
    out: dict[str, list[str]] = {}
    for skill, hits in recalled.items():
        kept = [e for e, _ in hits if not _both_latin_disjoint(skill, e)]
        if kept:
            out[skill] = kept
    return out


# ---------- 判定结果缓存 ----------
# 判定只取决于「岗位要求文本 × 候选人证据集」，与是哪个岗位无关，
# 所以可以跨岗位、跨匹配、跨会话复用。第二次匹配同一简历时模型调用直接归零。


def _pair_key(skill: str, evidence: str) -> str:
    return hashlib.sha256(f"{skill}\x00{evidence}".encode("utf-8")).hexdigest()


def _cache_key(skill: str, profile_fingerprint: str) -> str:
    """按「技能 + 简历证据指纹」缓存单条技能结论。

    为什么不用 (skill, evidence) 对做键
        主路径的输出来自"模型看了全部证据后的综合判断"，
        它的输入是**整个证据集**而不是某一条证据。所以键里放证据集的指纹。
        指纹变了（简历改过）自动失效，不会串味。
    """
    return hashlib.sha256(
        f"{skill}\x00{profile_fingerprint}".encode("utf-8")
    ).hexdigest()


def _load_cached(keys: dict[str, tuple[str, str]]) -> dict[str, dict]:
    """批量查缓存。DB 不可用时返回空，等价于全 miss，不影响正确性。

    keys: {cache_key: (skill, reason 占位)} —— 只需要键集合。
    """
    if not keys:
        return {}
    try:
        from ..db.pool import get_pool

        with get_pool().connection() as conn:
            rows = conn.execute(
                """
                SELECT cache_key, equivalent, reason, evidence
                  FROM skill_judge_cache WHERE cache_key = ANY(%s)
                """,
                (list(keys),),
            ).fetchall()
    except Exception as exc:  # noqa: BLE001 - 缓存挂了就当没有
        logger.debug("读取判定缓存失败（忽略）：%s", exc)
        return {}

    out: dict[str, dict] = {}
    for key, equivalent, reason, evidence in rows:
        out[key] = {
            "equivalent": bool(equivalent),
            "reason": reason or "",
            "evidence": evidence or "",
        }
    if out:
        logger.info("语义判定缓存命中 %d/%d 条", len(out), len(keys))
    return out


def _save_cached(results: dict[str, dict], skills: dict[str, str], model: str) -> None:
    """results: {cache_key: 结论}; skills: {cache_key: 技能原文}。"""
    if not results:
        return
    try:
        from ..db.pool import get_pool

        payload = [
            (key, skills.get(key, ""), data.get("evidence") or "",
             bool(data["equivalent"]), data.get("reason") or "", model)
            for key, data in results.items()
        ]
        with get_pool().connection() as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO skill_judge_cache
                        (cache_key, skill, evidence, equivalent, reason, model)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (cache_key) DO NOTHING
                    """,
                    payload,
                )
            conn.commit()
    except Exception as exc:  # noqa: BLE001 - 写失败只影响下次是否重算
        logger.debug("写入判定缓存失败（忽略）：%s", exc)


def _format_batch(skills: list[str], evidence_items: list[str]) -> str:
    lines = [f"{i}. {text}" for i, text in enumerate(evidence_items, start=1)]
    asks = [f"{i}. {s}" for i, s in enumerate(skills, start=1)]
    return (
        f"候选人的全部简历证据（共 {len(evidence_items)} 条）：\n"
        + "\n".join(lines)
        + f"\n\n要判定的岗位要求（共 {len(skills)} 条，逐条回答）：\n"
        + "\n".join(asks)
    )


async def _judge_batch(
    skills: list[str], evidence_items: list[str]
) -> dict[str, dict]:
    """判一批技能。返回 {技能原文: 结论}。失败返回空 dict。"""
    try:
        result = await chat_json(
            BATCH_PROMPT,
            _format_batch(skills, evidence_items),
            what="语义技能判定",
            # 每条要求要写一句话理由，实测 30 条 out≈1250 token，
            # 按 60 token/条 + 余量
            max_tokens=min(8000, 300 + 70 * len(skills)),
        )
        payload = parse_json_object(result.text, what="语义技能判定")
    except Exception as exc:  # noqa: BLE001
        logger.warning("语义判定调用失败（本批降级为纯规则匹配）：%s", exc)
        return {}

    judged: dict[str, dict] = {}
    for item in payload.get("results") or []:
        skill = str(item.get("skill") or "").strip()
        if not skill:
            continue
        ev = item.get("evidence")
        if isinstance(ev, list):
            ev_text = "；".join(str(x).strip() for x in ev[:2] if str(x).strip())
        else:
            ev_text = str(ev or "").strip()
        judged[skill] = {
            "equivalent": bool(item.get("equivalent")),
            "reason": str(item.get("reason") or "").strip(),
            "evidence": ev_text,
        }
    return judged


async def align_skills(
    resume_profile: dict,
    jobs: list[dict],
    *,
    prefs: dict | None = None,
    on_progress: Callable[[str], Awaitable[None]] | None = None,
) -> dict[tuple[int, str], dict]:
    """返回 {(job_id, 技能): {"evidence": ..., "reason": ...}}。

    模型不可用、调用失败或没有候选配对时返回空 dict —— 语义层缺席，
    主流程照常按纯规则走完。

    prefs 应与最终 rank() 的完全一致，否则候选池与实际判定会错位。
    """
    try:
        viable = _viable_jobs(resume_profile, jobs, prefs)
        evidence_items = build_evidence_items(resume_profile)
        if not viable or not evidence_items:
            return {}
        missed = _missed_skills(resume_profile, viable)
    except Exception as exc:  # noqa: BLE001
        logger.warning("语义候选构建失败，跳过语义判定：%s", exc)
        return {}

    if not missed:
        return {}

    skills = list(missed.keys())
    if len(skills) > MAX_SKILLS:
        logger.warning(
            "语义待判技能 %d 条超过上限 %d，截断（可能漏判）", len(skills), MAX_SKILLS
        )
        skills = skills[:MAX_SKILLS]

    # 证据量过大时退回向量召回，把 prompt 长度压下来
    per_skill_evidence: dict[str, list[str]] | None = None
    if len(evidence_items) > MAX_EVIDENCE_FULL:
        logger.info(
            "简历证据 %d 条超过 %d，语义判定退回向量召回路径",
            len(evidence_items), MAX_EVIDENCE_FULL,
        )
        per_skill_evidence = _fallback_pairs(resume_profile, missed, evidence_items)

    # 缓存键带证据集指纹：简历改过自动失效，不会拿旧结论套新简历
    fingerprint = hashlib.sha256(
        "\x00".join(evidence_items).encode("utf-8")
    ).hexdigest()[:32]
    key_by_skill = {s: _cache_key(s, fingerprint) for s in skills}
    cached = _load_cached(set(key_by_skill.values()))

    decided: dict[str, dict] = {}
    for skill in skills:
        data = cached.get(key_by_skill[skill])
        if data:
            decided[skill] = data

    pending = [s for s in skills if s not in decided]
    if pending:
        if per_skill_evidence is not None:
            # 降级路径：每个技能只带自己的候选证据，单独批
            batches: list[tuple[list[str], list[str]]] = []
            for skill in pending:
                ev = per_skill_evidence.get(skill)
                if ev:
                    batches.append(([skill], ev))
                else:
                    # 向量也没召回到候选：保持未命中，不送模型
                    decided[skill] = {
                        "equivalent": False, "reason": "无相关证据", "evidence": "",
                    }
        else:
            batches = [
                (pending[i : i + SKILLS_PER_BATCH], evidence_items)
                for i in range(0, len(pending), SKILLS_PER_BATCH)
            ]

        if on_progress and len(batches) > 1:
            await on_progress(
                f"语义判定：{len(pending)} 项技能要求，分 {len(batches)} 批复判"
            )

        # 小并发跑批。实测 4 并发触发网关限流（反而更慢），2 并发稳定。
        # 用信号量而不是 gather 全量：批数可能很多，全量并发会打爆连接池。
        sem = asyncio.Semaphore(BATCH_CONCURRENCY)

        async def _run_one(idx: int, batch_skills: list[str], batch_evidence: list[str]):
            async with sem:
                if len(batches) > 1:
                    logger.info(
                        "语义判定第 %d/%d 批（%d 条）",
                        idx, len(batches), len(batch_skills),
                    )
                return await _judge_batch(batch_skills, batch_evidence)

        results = await asyncio.gather(
            *(_run_one(i, s, e) for i, (s, e) in enumerate(batches, start=1))
        )
        for judged in results:
            for skill, data in judged.items():
                decided[skill] = data

        # 只缓存主路径结果（降级路径的输入是候选证据，不代表完整证据集）
        if per_skill_evidence is None:
            to_cache = {
                key_by_skill[s]: decided[s]
                for s in pending
                if s in decided and s in key_by_skill
            }
            _save_cached(
                to_cache,
                {key_by_skill[s]: s for s in pending if s in key_by_skill},
                settings.llm_model,
            )

    # 回填：技能级结论 → 岗位级结论（一个技能可能被多个岗位要求）
    aligned: dict[tuple[int, str], dict] = {}
    for skill, job_ids in missed.items():
        data = decided.get(skill)
        if not data or not data.get("equivalent"):
            continue
        info = {
            "evidence": data.get("evidence") or "",
            "reason": data.get("reason") or "",
        }
        for job_id in job_ids:
            aligned[(job_id, skill)] = info

    upgraded = sum(
        1 for skill in missed if (decided.get(skill) or {}).get("equivalent")
    )
    logger.info(
        "语义判定完成：候选岗位 %d，待判技能 %d，判为具备 %d → 岗位级升级 %d 条",
        len(viable), len(skills), upgraded, len(aligned),
    )
    return aligned
