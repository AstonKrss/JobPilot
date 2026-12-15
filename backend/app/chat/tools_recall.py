"""召回与排序：把 chat/agent.py 里的检索管线抽成可复用函数。

为什么抽出来
    多步执行器的 search 步骤需要「按意图 + 城市 + 薪资下限检索并判定」，
    而这段逻辑原来内联在 handle_message 里（300 行 if/else 的一部分）。
    不抽出来就没法从 planner 调用。

与 chat/agent.py 的关系
    这里保留**简洁版**：意图用词表扩展（不调模型，因为多步链路里
    每步都等一次模型调用会让整体延迟不可接受）。
    chat/agent.py 的版本还带语义判定缓存、进度回调等，两者行为一致但
    这里更轻 —— 适合"先看有没有"这种判断性调用。
"""

from __future__ import annotations

import logging

from ..match.engine import Decision, rank
from ..match.semantic import cosine, embed
from .agent import _fragments, _job_doc  # 复用同一个文档拼接与片段切分口径

logger = logging.getLogger(__name__)

# 向量召回上限：够覆盖"方向像"的全部，又不至于让判定层白跑
RECALL_LIMIT = 25
RECALL_MAX = 40


def _expand_by_vocab(intent: str) -> list[str]:
    """用词表扩展检索词。词表没命中就返回空（不调模型）。"""
    if not intent:
        return []
    try:
        from ..match.domain_vocab import expand_query

        return expand_query(intent) or []
    except Exception:  # noqa: BLE001
        return []


def _semantic_order(intent: str, queries: list[str], jobs: list[dict]) -> dict[int, float]:
    """意图 + 扩展词对岗位文档的向量相似度。"""
    qs = [q for q in [intent, *queries] if q]
    if not qs or not jobs:
        return {}
    docs = [(j, _job_doc(j)) for j in jobs]
    docs = [(j, d) for j, d in docs if d]
    if not docs:
        return {}
    vectors = embed(qs + [d for _, d in docs])
    if vectors is None:
        return {}
    qvecs = vectors[: len(qs)]
    out: dict[int, float] = {}
    for (job, _), vec in zip(docs, vectors[len(qs):]):
        out[int(job.get("job_id") or 0)] = round(max(cosine(q, vec) for q in qvecs), 4)
    return out


def _parse_salary_monthly(text: str | None) -> float | None:
    """从薪资字符串里估出月薪下限。

    JD 里的写法极其杂乱：「15-25K」「8000-12000元/月」「面议」「200元/天」。
    这里只做**粗估**，目的是过滤掉明显低于用户预期的岗位 ——
    精确比对做不到，也不该做（数据本身不可靠）。

    返回值单位：元/月（税前）。无法判断时返回 None（不参与过滤）。
    """
    if not text:
        return None
    import re

    s = str(text).lower().replace(" ", "")
    # 日薪：「200元/天」「200/天」
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:元)?/天", s)
    if m:
        return float(m.group(1)) * 22
    # 时薪：「25元/小时」
    m = re.search(r"(\d+(?:\.\d+)?)\s*(?:元)?/(?:小时|h)", s)
    if m:
        return float(m.group(1)) * 8 * 22
    # 千为单位：「15-25k」「15k」
    m = re.search(r"(\d+(?:\.\d+)?)\s*[-~至]\s*(\d+(?:\.\d+)?)\s*k", s)
    if m:
        return float(m.group(1)) * 1000
    m = re.search(r"(\d+(?:\.\d+)?)\s*k", s)
    if m:
        return float(m.group(1)) * 1000
    # 万/年：「15-25万/年」
    m = re.search(r"(\d+(?:\.\d+)?)\s*[-~至]\s*(\d+(?:\.\d+)?)\s*万", s)
    if m:
        return float(m.group(1)) * 10000 / 12
    m = re.search(r"(\d+(?:\.\d+)?)\s*万", s)
    if m:
        return float(m.group(1)) * 10000 / 12
    # 纯数字：「8000-12000」（默认按月）
    m = re.search(r"(\d{4,6})\s*[-~至]\s*(\d{4,6})", s)
    if m:
        return float(m.group(1))
    m = re.search(r"(\d{4,6})", s)
    if m:
        return float(m.group(1))
    return None


def recall_and_rank(
    *,
    intent: str,
    profile: dict,
    jobs: list[dict],
    prefs: dict,
    limit: int = 6,
    salary_min_daily: int | None = None,
) -> tuple[list[dict], list[dict], dict]:
    """按方向召回 → 跑四层判定 → 返回 (能投, 方向对但卡住, meta)。

    与 chat/agent.py 的 _recall_candidates + rank 保持同一口径，
    但简化：不做语义裁定（那要调模型）、不做方向内排序的复杂加权。
    """
    if not jobs:
        return [], [], {"candidate_count": 0, "filtered": {}}

    terms = [t for t in [intent, *_expand_by_vocab(intent)] if t and len(t) >= 2]
    frags = _fragments(*terms) if terms else []

    # 字面召回
    lexical_ids: list[int] = []
    if frags:
        for j in jobs:
            title = str(j.get("title") or "")
            if any(f in title for f in frags):
                lexical_ids.append(int(j["job_id"]))

    # 向量召回
    sims = _semantic_order(intent, terms[1:], jobs)
    by_sim = sorted(jobs, key=lambda j: -sims.get(int(j["job_id"]), 0.0))
    vector_ids = [int(j["job_id"]) for j in by_sim[:RECALL_LIMIT]]

    keep = list(dict.fromkeys([*lexical_ids, *vector_ids]))
    if len(keep) > RECALL_MAX:
        lexical_set = set(lexical_ids)
        keep = sorted(
            keep, key=lambda jid: (0 if jid in lexical_set else 1, -sims.get(jid, 0.0))
        )[:RECALL_MAX]

    keep_set = set(keep)
    candidates = [j for j in by_sim if int(j["job_id"]) in keep_set]

    filtered: dict[str, int] = {}
    # 薪资下限过滤：只过滤**明确低于预期**的，未知薪资的保留（不惩罚信息缺失）
    #
    # 2026-12-14 修：库里的字段名是 salary_raw（job_profile 列），
    # 而这里原来读 salary_text / salary —— 两个键都不存在，
    # _parse_salary_monthly 永远拿到 None，整段过滤是死代码。
    # 用户说「工资要一天 200 以上」，系统照常返回日薪不明的岗位，
    # 回复里也不提「薪资条件没生效」。现在三处都认。
    if salary_min_daily:
        floor = salary_min_daily * 22
        kept: list[dict] = []
        dropped = 0
        unknown = 0
        for j in candidates:
            raw = j.get("salary_raw") or j.get("salary_text") or j.get("salary")
            monthly = _parse_salary_monthly(raw)
            if monthly is None:
                unknown += 1
                kept.append(j)
                continue
            if monthly < floor:
                dropped += 1
                continue
            kept.append(j)
        if dropped:
            filtered[f"薪资低于 {salary_min_daily} 元/天（按 22 天算月薪）"] = dropped
        # 未知薪资要如实报出来，否则用户以为筛选生效了
        if unknown and dropped == 0:
            filtered[f"薪资未标注、未参与过滤"] = unknown
        candidates = kept

    # 四层判定
    results = rank(profile, candidates, prefs)
    passed = [r for r in results if r.decision is not Decision.REJECT]
    rejected = [r for r in results if r.decision is Decision.REJECT]

    cand_by_id = {int(j.get("job_id") or 0): j for j in candidates}

    def _to_dict(r, column: str) -> dict:
        j = cand_by_id.get(r.job_id) or {}
        return {
            "job_id": r.job_id,
            "title": r.title,
            "company": r.company,
            "city": j.get("city"),
            "url": j.get("url"),
            # salary_raw 才是库里的列名（job_profile.salary_raw）。
            # 2026-12-15 验收实测：过滤逻辑改了但这里没改，
            # 用户说了"一天 200 以上"，卡片上薪资永远显示 None，
            # 没法确认筛选真的跑了。三处键名都认。
            "salary": j.get("salary_raw") or j.get("salary_text") or j.get("salary"),
            "score": r.score,
            "decision": r.decision.value,
            "column": column,
            "missed_skills": r.missed_skills,
            "reasons": list(r.reasons or []),
        }

    # 方向内判定：标题片段命中 或 向量相似度达标。
    # 这是把「能投」和「方向对」分开的关键 —— 一个 AI 产品经理岗
    # 可能因为学历城市都符合而「能投」，但用户问的是量子计算，
    # 它显然不是答案。条件分支（要不要去主动抓）必须看方向对不对，
    # 而不是"有没有能投的"（2026-12-14 实测踩到）。
    BLOCKED_MIN_SIM = 0.55

    def _in_direction(r) -> bool:
        title = str((cand_by_id.get(r.job_id) or {}).get("title") or "")
        if frags and any(f in title for f in frags):
            return True
        return sims.get(r.job_id, 0.0) >= BLOCKED_MIN_SIM

    # 能投的：方向内优先，再按分数降序
    passed.sort(key=lambda r: (0 if _in_direction(r) else 1, -(r.score or 0)))
    top = [_to_dict(r, "fit") for r in passed[:limit]]
    for j in top:
        row = next((r for r in passed if r.job_id == j["job_id"]), None)
        j["in_direction"] = bool(row and _in_direction(row))

    direction_hits = sum(1 for j in top if j.get("in_direction"))

    # 方向对但投不进的：取相似度最高的几个
    blocked_sorted = sorted(rejected, key=lambda r: -sims.get(r.job_id, 0.0))[:3]
    blocked = [_to_dict(r, "blocked") for r in blocked_sorted]

    return top, blocked, {
        "candidate_count": len(candidates),
        "lexical": len(lexical_ids),
        "vector": len(vector_ids),
        "direction_hits": direction_hits,
        "filtered": filtered,
    }
