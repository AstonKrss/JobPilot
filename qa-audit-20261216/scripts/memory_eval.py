# -*- coding: utf-8 -*-
"""情节召回定量评测：通过 QA 库写入受控记忆，调用真实 /api/memory/recall。
运行：DATABASE_URL=postgresql://postgres@127.0.0.1:5433/ragjob_qa .venv/Scripts/python.exe qa-audit-20261216/scripts/memory_eval.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("DATABASE_URL", "postgresql://postgres@127.0.0.1:5433/ragjob_qa")

from app.db.pool import get_pool  # noqa: E402
from app.match import semantic  # noqa: E402
from app.memory import episode as ep  # noqa: E402
from psycopg.types.json import Jsonb  # noqa: E402

QA = "http://127.0.0.1:8010"
OUT = ROOT / "qa-audit-20261216" / "data" / "memory_eval.json"

# (key, topic, summary, age_days, hit_count, last_hit_ago_days)
CASES = [
    ("q_ai_gz", "广州AI应用开发实习面试复盘", "广州一家 AI 应用公司面试问了 RAG 检索、Prompt 设计和 FastAPI 项目细节，建议准备项目量化指标。", 2, 0, None),
    ("q_sz_backend", "深圳后端实习Offer薪资谈判", "深圳后端实习 offer 月薪 6k，HR 表示可谈，候选人期望 7k，建议用已有实习经历争取。", 5, 2, 3),
    ("q_resume_star", "简历项目经历STAR量化改写", "项目经历用 STAR 法改写，补充 QPS、延迟下降比例和用户规模，避免只写负责开发。", 1, 0, None),
    ("q_algorithm", "算法笔试刷题计划", "笔试准备按数组、链表、二叉树、动态规划四阶段刷题，每周复盘错题并限时模拟。", 10, 1, 5),
    ("q_pm", "产品经理实习岗位避坑", "产品经理实习要确认是否只做会议纪要或数据标注，优先选择能参与需求分析和原型设计的岗位。", 20, 0, None),
    ("q_soe", "国企校招时间线与批次", "国企校招集中在九月到十一月，提前批和正式批流程不同，体检与背调通常安排在次年春季。", 35, 1, 20),
    ("q_rag_interview", "RAG项目面试高频问题", "RAG 项目面试常问切块策略、召回评估、重排、幻觉控制与引用溯源，需要准备离线评测指标。", 3, 0, None),
    ("q_outsourcing", "外包岗位识别与筛选", "外包岗位常见特征是驻场、人力派遣、服务商签约，简历贬值风险高，筛选时应看劳动合同主体。", 60, 3, 45),
    ("q_foshan_manufacturing", "佛山制造业IT岗位对比", "佛山制造业 IT 岗位稳定但技术栈偏旧，美的系公司项目规范，适合作为实习保底选择。", 90, 0, None),
    ("q_onboard", "实习到岗时间与HR沟通", "实习到岗时间应明确每周出勤天数和持续月数，避免在面试阶段承诺无法保证的长期实习。", 15, 0, None),
    ("q_group_interview", "群面无领导小组讨论技巧", "群面中优先承担时间管理或总结陈述角色，观点要引用材料事实，避免抢话和空泛表态。", 7, 0, None),
    ("q_tech_deep_dive", "技术面项目深挖高频问题", "技术面会追问项目瓶颈、方案取舍、失败复盘和个人贡献边界，回答要具体到指标与实现。", 4, 0, None),
    # 同主题新/旧对照
    ("q_cd_old", "成都嵌入式实习通勤与住宿(旧)", "成都嵌入式实习通勤方案：建议住在高新区附近，地铁通勤约二十分钟。", 180, 50, 120),
    ("q_cd_new", "成都嵌入式实习通勤与住宿(新)", "成都嵌入式实习通勤方案更新：公司搬到天府新区，建议地铁一号线沿线租房，通勤约三十五分钟。", 1, 0, None),
    # 干扰项：与求职无关
    ("d_weather", "周末天气与出行", "周末有小雨，气温下降，适合室内活动，出门记得带伞。", 2, 0, None),
    ("d_cook", "红烧肉家常做法", "五花肉焯水后炒糖色，加入生抽老抽和热水小火炖四十分钟即可。", 3, 0, None),
    ("d_travel", "云南旅行路线", "大理丽江香格里拉七日游，建议先飞昆明再坐动车到大理。", 5, 0, None),
    ("d_fitness", "减脂训练计划", "每周三次力量训练加两次有氧，控制热量缺口并保证蛋白质摄入。", 1, 0, None),
    ("d_movie", "科幻电影推荐", "推荐星际穿越和银翼杀手2049，适合喜欢硬科幻的观众。", 4, 0, None),
    ("d_pet", "猫砂选择经验", "豆腐猫砂结团快粉尘少，膨润土猫砂脚感好但容易带出盆外。", 6, 0, None),
    ("d_car", "汽车保养机油型号", "自吸发动机可用5W-30全合成机油，涡轮车型建议0W-40并按时更换机滤。", 8, 0, None),
    ("d_stock", "基金定投策略", "宽基指数基金定投分散风险，设置止盈线并避免频繁择时。", 9, 0, None),
    ("d_game", "开放世界游戏推荐", "喜欢探索可以试试塞尔达传说和艾尔登法环，节奏和难度差异较大。", 11, 0, None),
    ("d_music", "民谣吉他入门", "先练C大调和弦转换，再学分解和弦节奏型，每天练习二十分钟。", 12, 0, None),
]

# 查询 -> 期望命中的 key（id 在写入后映射）
EVAL_QUERIES = [
    ("广州AI应用开发实习面试都问什么", "q_ai_gz"),
    ("深圳后端实习生offer薪资怎么谈", "q_sz_backend"),
    ("简历项目经历怎么量化", "q_resume_star"),
    ("算法笔试怎么准备刷题", "q_algorithm"),
    ("产品经理实习岗位有哪些坑", "q_pm"),
    ("国企校招时间线是什么时候", "q_soe"),
    ("RAG项目面试会问哪些问题", "q_rag_interview"),
    ("怎么识别外包岗位", "q_outsourcing"),
    ("佛山制造业IT岗位怎么样", "q_foshan_manufacturing"),
    ("实习到岗时间怎么和HR沟通", "q_onboard"),
    ("群面有什么技巧", "q_group_interview"),
    ("技术面项目深挖会问什么", "q_tech_deep_dive"),
    ("成都嵌入式实习通勤住哪里", "q_cd_new"),
]

IRRELEVANT_QUERIES = [
    "火星表面大气成分是什么",
    "量子纠缠的数学证明",
    "计算流体力学有限元网格划分",
    "中世纪欧洲城堡建筑结构",
    "癌细胞凋亡信号通路",
    "船舶柴油机推进原理",
]


def main():
    pool = get_pool()
    texts = [f"{topic}｜{summary}" for _, topic, summary, *_ in CASES]
    vecs = semantic.embed(texts)
    assert vecs and len(vecs) == len(CASES), "embedding 失败"
    now = datetime.now(timezone.utc)
    created_ids = []
    key_to_id = {}
    with pool.connection() as conn:
        for (key, topic, summary, age_days, hits, last_ago), vec in zip(CASES, vecs):
            created = now - timedelta(days=age_days)
            last_hit = now - timedelta(days=last_ago) if last_ago is not None else None
            blob = ep._to_bytes(vec)
            row = conn.execute(
                """
                INSERT INTO episode (conversation_id, topic, summary, facts, embedding,
                                     created_at, hit_count, last_hit_at)
                VALUES (NULL, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (topic, summary, Jsonb([f"QA受控记忆:{key}"]), blob, created, hits, last_hit),
            ).fetchone()
            eid = int(row[0])
            created_ids.append(eid)
            key_to_id[key] = eid
        conn.commit()

    s = requests.Session()
    results = []
    for query, expected_key in EVAL_QUERIES:
        t0 = time.time()
        r = s.get(QA + "/api/memory/recall", params={"q": query, "top_k": 3}, timeout=60)
        ms = round((time.time() - t0) * 1000, 1)
        data = r.json() if r.status_code == 200 else {}
        ids = [i["id"] for i in data.get("items", [])]
        target = key_to_id[expected_key]
        try:
            rank = ids.index(target) + 1
        except ValueError:
            rank = None
        results.append({
            "query": query, "expected": expected_key, "expected_id": target,
            "returned_ids": ids, "returned_topics": [i.get("topic") for i in data.get("items", [])],
            "rank": rank, "recall@1": rank == 1, "recall@3": rank is not None and rank <= 3,
            "scores": [(i.get("score"), i.get("sim")) for i in data.get("items", [])],
            "ms": ms, "status": r.status_code,
        })

    # 无关查询
    irr = []
    for query in IRRELEVANT_QUERIES:
        r = s.get(QA + "/api/memory/recall", params={"q": query, "top_k": 3}, timeout=60)
        data = r.json() if r.status_code == 200 else {}
        irr.append({"query": query, "count": data.get("count"),
                    "topics": [i.get("topic") for i in data.get("items", [])],
                    "scores": [(i.get("score"), i.get("sim")) for i in data.get("items", [])],
                    "status": r.status_code})

    # 新/旧冲突专项
    old_vs_new = next(x for x in results if x["expected"] == "q_cd_new")
    old_rank = old_vs_new["returned_ids"].index(key_to_id["q_cd_old"]) + 1 if key_to_id["q_cd_old"] in old_vs_new["returned_ids"] else None
    old_vs_new["old_rank"] = old_rank

    # 重复召回稳定性 + 高频旧记忆不霸榜
    stability_ranks = []
    for _ in range(5):
        r = s.get(QA + "/api/memory/recall", params={"q": "广州AI应用开发实习面试都问什么", "top_k": 3}, timeout=60)
        ids = [i["id"] for i in r.json().get("items", [])] if r.status_code == 200 else []
        stability_ranks.append((ids.index(key_to_id["q_ai_gz"]) + 1) if key_to_id["q_ai_gz"] in ids else None)

    # 清理受控记忆
    with pool.connection() as conn:
        conn.execute("DELETE FROM episode WHERE id = ANY(%s)", (created_ids,))
        conn.commit()

    n = len(results)
    r1 = sum(1 for x in results if x["recall@1"])
    r3 = sum(1 for x in results if x["recall@3"])
    mrr = sum((1.0 / x["rank"]) if x["rank"] else 0.0 for x in results) / n
    fp = sum(1 for x in irr if (x["count"] or 0) > 0)
    lat = sorted(x["ms"] for x in results)
    fresh = []
    for (q, k), res in zip(EVAL_QUERIES, results):
        age = next(c[3] for c in CASES if c[0] == k)
        if age <= 20:
            fresh.append(res)
    fresh_r1 = sum(1 for x in fresh if x["recall@1"])
    fresh_r3 = sum(1 for x in fresh if x["recall@3"])
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "fresh_subset": {"n": len(fresh), "recall@1": round(fresh_r1 / max(1, len(fresh)), 4),
                         "recall@3": round(fresh_r3 / max(1, len(fresh)), 4)},
        "queries": n, "recall@1": round(r1 / n, 4), "recall@3": round(r3 / n, 4),
        "mrr": round(mrr, 4), "recall_at_1_count": f"{r1}/{n}", "recall_at_3_count": f"{r3}/{n}",
        "irrelevant_queries": len(irr), "irrelevant_injected": fp,
        "noise_injection_rate": round(fp / len(irr), 4),
        "latency_ms_p50": lat[len(lat) // 2], "latency_ms_max": max(lat),
        "new_vs_old": {"new_rank": old_vs_new["rank"], "old_rank": old_rank,
                       "returned_ids": old_vs_new["returned_ids"],
                       "expected_ids": {k: key_to_id[k] for k in ("q_cd_old", "q_cd_new")}},
        "repeat_stability_ranks": stability_ranks,
        "remote_model_used": False,
    }
    OUT.write_text(json.dumps({"summary": summary, "results": results, "irrelevant": irr}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    pool.close()


if __name__ == "__main__":
    main()
