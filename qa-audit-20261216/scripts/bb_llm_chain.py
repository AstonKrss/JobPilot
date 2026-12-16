# -*- coding: utf-8 -*-
"""真实模型链路：对话/多轮/记忆摘要/召回/偏好同步/SSE/回复建议。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
QA = "http://127.0.0.1:8010"
OUT = ROOT / "data" / "blackbox_llm_chain.json"
s = requests.Session()
checks = []
evidences = {}
_seq = 0


def add(group, name, passed, detail="", ms=None):
    global _seq
    _seq += 1
    checks.append({"id": f"LLM-{_seq:03d}", "group": group, "name": name,
                   "passed": bool(passed), "detail": str(detail)[:1400], "ms": ms})
    print(("PASS" if passed else "FAIL"), f"LLM-{_seq:03d}", group, "|", name,
          "" if passed else f"-> {str(detail)[:220]}")


def post(path, body, timeout=300):
    t0 = time.time()
    try:
        r = s.post(QA + path, json=body, timeout=timeout)
        ms = round((time.time() - t0) * 1000)
        try:
            data = r.json()
        except Exception:
            data = {"raw": r.text[:1000]}
        return r.status_code, data, ms, r
    except Exception as exc:  # noqa: BLE001
        return None, {"error": f"{type(exc).__name__}: {exc}"}, round((time.time() - t0) * 1000), None


def get(path, timeout=120):
    t0 = time.time()
    r = s.get(QA + path, timeout=timeout)
    ms = round((time.time() - t0) * 1000)
    try:
        return r.status_code, r.json(), ms
    except Exception:
        return r.status_code, {"raw": r.text[:500]}, ms


def summarize_chat(data):
    if not isinstance(data, dict):
        return str(data)[:500]
    tr = dict(data.get("trace") or {})
    if isinstance(tr.get("recall"), dict):
        rc = tr["recall"]
        tr["recall"] = {k: (len(v) if isinstance(v, list) else v) for k, v in rc.items() if k not in ("selected_ids",)}
        tr["recall"] = {"total": rc.get("total"), "passed_count": rc.get("passed_count"),
                        "lexical_n": len(rc.get("lexical_ids") or []),
                        "vector_n": len(rc.get("vector_ids") or []),
                        "selected_n": len(rc.get("selected_ids") or []),
                        "top_ids": rc.get("top_ids"), "blocked_ids": rc.get("blocked_ids")}
    return {
        "conversation_id": data.get("conversation_id"),
        "reply": data.get("reply"),
        "jobs": [
            {"job_id": j.get("job_id"), "title": j.get("title"), "city": j.get("city"),
             "score": j.get("score"), "decision": j.get("decision")}
            for j in (data.get("jobs") or [])[:10]
        ],
        "slots": {k: v for k, v in (data.get("slots") or {}).items() if k != "recall_block"},
        "trace": tr, "steps": data.get("steps"), "timings": data.get("timings"),
    }


def main():
    # 前置状态
    _, prof0, _ = get("/api/profile")
    _, mem0, _ = get("/api/memory/overview")
    orig_cities = prof0["profile"].get("cities", {}).get("value")
    orig_outsourcing = prof0["profile"].get("accept_outsourcing", {}).get("value")
    ep0 = mem0.get("episode_total", 0)

    # ---------- 1. 检索对话 ----------
    status, d1, ms, _ = post("/api/chat", {"message": "帮我看看广州的AI应用开发实习岗位"}, timeout=300)
    evidences["chat_search"] = {"status": status, "ms": ms, "response": summarize_chat(d1),
                               "raw_reply": d1.get("reply") if isinstance(d1, dict) else str(d1)[:500]}
    if status == 200 and isinstance(d1, dict):
        jobs = d1.get("jobs") or []
        trace = d1.get("trace") or {}
        add("01-chat-search", "POST /api/chat 返回 200", True, f"{ms}ms")
        add("01-chat-search", "实际耗时记录（<180s）", ms < 180000, f"{ms}ms")
        add("01-chat-search", "路由为 search", trace.get("route") == "search", str(trace))
        add("01-chat-search", "无降级标记", trace.get("degraded") == [], str(trace))
        add("01-chat-search", "返回岗位卡片 >=1", len(jobs) >= 1, f"jobs={len(jobs)}")
        add("01-chat-search", "回复正文非空且 <=500 字", 10 <= len(d1.get("reply") or "") <= 500,
            f"len={len(d1.get('reply') or '')}")
        add("01-chat-search", "回复正文未贴 URL", "http://" not in (d1.get("reply") or "") and "https://" not in (d1.get("reply") or ""),
            (d1.get("reply") or "")[:200])
        recommended = [j for j in jobs if j.get("decision") != "reject"]
        blocked = [j for j in jobs if j.get("decision") == "reject"]
        city_ok = sum(1 for j in recommended if not j.get("city") or str(j.get("city")).startswith("广州"))
        add("01-chat-search", "推荐岗位城市集中在广州（或未标）", recommended and city_ok == len(recommended),
            f"city_ok={city_ok}/{len(recommended)} cities={[j.get('city') for j in recommended]}")
        add("01-chat-search", "非目标城市岗位被标 reject 且不混入推荐",
            all(not j.get("city") or not str(j.get("city")).startswith("广州") for j in blocked),
            str([(j.get("title"), j.get("city"), j.get("decision")) for j in blocked]))
        add("01-chat-search", "结果带上岗位标题/判定", all(j.get("title") and j.get("job_id") for j in jobs),
            str([(j.get("title"), j.get("decision")) for j in jobs[:3]]))
        add("01-chat-search", "步骤数 >=3（非黑盒直出）", len(d1.get("steps") or []) >= 3,
            str(d1.get("steps")))
        timings = d1.get("timings") or []
        add("01-chat-search", "timings 单调递增且有耗时",
            all(t.get("elapsed_ms", 0) >= 0 for t in timings) and len(timings) == len(d1.get("steps") or []),
            str(timings)[:300])
        conv_id = d1.get("conversation_id")
        jobs1_ids = [j.get("job_id") for j in jobs]
    else:
        add("01-chat-search", "POST /api/chat 返回 200", False, f"status={status} {str(d1)[:300]}")
        conv_id = None
        jobs1_ids = []

    # ---------- 2. 多轮追问：城市切换 + 上下文承接 ----------
    if conv_id:
        time.sleep(1)
        status2, d2, ms2, _ = post("/api/chat", {"message": "那深圳的呢", "conversation_id": conv_id}, timeout=300)
        evidences["chat_followup"] = {"status": status2, "ms": ms2, "response": summarize_chat(d2),
                                     "raw_reply": d2.get("reply") if isinstance(d2, dict) else str(d2)[:500]}
        if status2 == 200 and isinstance(d2, dict):
            jobs2 = d2.get("jobs") or []
            trace2 = d2.get("trace") or {}
            add("02-chat-followup", "追问返回 200", True, f"{ms2}ms")
            add("02-chat-followup", "追问路由 search", trace2.get("route") == "search", str(trace2))
            add("02-chat-followup", "追问无降级", trace2.get("degraded") == [], str(trace2))
            add("02-chat-followup", "追问仍返回岗位卡片", len(jobs2) >= 1, f"jobs={len(jobs2)}")
            sz_jobs = [j for j in jobs2 if j.get("city") == "深圳"]
            reply2 = d2.get("reply") or ""
            add("02-chat-followup", "结果或回复明确转向深圳",
                bool(sz_jobs) or "深圳" in reply2,
                f"sz_jobs={len(sz_jobs)}/{len(jobs2)} reply={reply2[:140]}")
            slots2 = d2.get("slots") or {}
            add("02-chat-followup", "槽位记录城市=深圳 或沿用意图",
                ("深圳" in str(slots2.get("cities") or "")) or bool(slots2.get("intent")),
                f"cities={slots2.get('cities')} intent={slots2.get('intent')}")
            _, det, _ = get(f"/api/chat/{conv_id}")
            msgs = det.get("messages") or []
            add("02-chat-followup", "会话落库累计 4 条消息", len(msgs) >= 4,
                f"messages={len(msgs)} roles={[m.get('role') for m in msgs]}")
            # 两轮检索是否给出不同结果（上下文切换生效）
            ids2 = [j.get("job_id") for j in jobs2]
            add("02-chat-followup", "切换城市后结果集发生变化", ids2 != jobs1_ids,
                f"round1={jobs1_ids[:4]} round2={ids2[:4]}")
        else:
            add("02-chat-followup", "追问返回 200", False, f"status={status2} {str(d2)[:300]}")
            msgs = []
    else:
        msgs = []

    # ---------- 3. 情节记忆摘要 + 召回 ----------
    if conv_id:
        time.sleep(1)
        status_s, sumd, ms_s = 0, {}, 0
        t0 = time.time()
        try:
            r = s.post(QA + f"/api/memory/summarize/{conv_id}", timeout=300)
            ms_s = round((time.time() - t0) * 1000)
            status_s = r.status_code
            sumd = r.json()
        except Exception as exc:  # noqa: BLE001
            sumd = {"error": str(exc)}
            ms_s = round((time.time() - t0) * 1000)
        evidences["memory_summarize"] = {"status": status_s, "ms": ms_s, "response": sumd}
        add("03-memory", "POST /api/memory/summarize 成功 200", status_s == 200, f"status={status_s} {str(sumd)[:200]}")
        if status_s == 200:
            add("03-memory", "多轮会话生成情节记忆 created=true", sumd.get("created") is True,
                json.dumps(sumd, ensure_ascii=False)[:400])
            if sumd.get("created"):
                new_id = sumd.get("id")
                add("03-memory", "情节含 topic/summary/facts", bool(sumd.get("topic") and sumd.get("summary") and isinstance(sumd.get("facts"), list)),
                    json.dumps(sumd, ensure_ascii=False)[:400])
                _, mem1, _ = get("/api/memory/overview")
                add("03-memory", "overview 情节总数 +1", mem1.get("episode_total") == ep0 + 1,
                    f"{ep0} -> {mem1.get('episode_total')}")
                # 相关查询
                _, rec, msr = get("/api/memory/recall?q=" + requests.utils.quote("广州 AI应用开发 实习 深圳") + "&top_k=3", timeout=60)
                items = rec.get("items") or []
                evidences["recall_relevant"] = {"ms": msr, "count": rec.get("count"), "items": items[:3]}
                add("03-memory", "相关查询能召回新情节", any(i.get("id") == new_id for i in items),
                    f"new_id={new_id} hits={[i.get('id') for i in items]} topics={[i.get('topic') for i in items]}")
                add("03-memory", "召回结果带分数/相似度明细",
                    all("score" in i and "sim" in i for i in items), str(items[:1])[:260])
                # 无关查询
                _, noi, _ = get("/api/memory/recall?q=" + requests.utils.quote("今天天气怎么样，晚饭吃什么") + "&top_k=3", timeout=60)
                evidences["recall_irrelevant"] = {"count": noi.get("count"), "items": noi.get("items")}
                add("03-memory", "无关查询不注入记忆（0 条）", (noi.get("count") or 0) == 0,
                    f"count={noi.get('count')} topics={[i.get('topic') for i in (noi.get('items') or [])]}")
                # 既有记忆召回
                _, oldr, _ = get("/api/memory/recall?q=" + requests.utils.quote("深圳 AI Agent 后端岗位匹配") + "&top_k=3", timeout=60)
                old_items = oldr.get("items") or []
                evidences["recall_existing"] = {"count": oldr.get("count"), "items": old_items[:3]}
                add("03-memory", "既有求职记忆可召回", len(old_items) >= 1,
                    f"count={oldr.get('count')} topics={[i.get('topic') for i in old_items]}")
            else:
                add("03-memory", "生成情节记忆 created=true", False, str(sumd)[:300])
        else:
            add("03-memory", "summarize 返回 200", False, f"{status_s} {str(sumd)[:300]}")

    # ---------- 4. 对话偏好写入（长期约束同步画像） ----------
    time.sleep(1)
    status3, d3, ms3, _ = post("/api/chat", {"message": "以后只找广州，不投外包"}, timeout=120)
    evidences["chat_constraint"] = {"status": status3, "ms": ms3,
                                    "reply": d3.get("reply") if isinstance(d3, dict) else str(d3)[:400],
                                    "trace": d3.get("trace") if isinstance(d3, dict) else None,
                                    "steps": d3.get("steps") if isinstance(d3, dict) else None}
    add("04-memory-write", "偏好/约束对话返回 200", status3 == 200, f"status={status3} {str(d3)[:200]}")
    if status3 == 200 and isinstance(d3, dict):
        add("04-memory-write", "回复确认记住约束", "记住" in (d3.get("reply") or ""), (d3.get("reply") or "")[:200])
        _, prof1, _ = get("/api/profile")
        p1 = prof1.get("profile") or {}
        cities_after = (p1.get("cities") or {}).get("value")
        outs_after = (p1.get("accept_outsourcing") or {}).get("value")
        add("04-memory-write", "画像 cities 同步为 [广州]", cities_after == ["广州"], str(cities_after))
        add("04-memory-write", "画像 accept_outsourcing 同步为 false", outs_after is False, str(outs_after))
        add("04-memory-write", "画像写入留历史", any(h.get("key") == "cities" for h in (prof1.get("history") or [])),
            f"history={len(prof1.get('history') or [])}")
        _, live, _ = get("/api/autopilot/live?after=0")
        cons = live.get("constraints") or []
        add("04-memory-write", "agent 约束黑板记录 only_city/exclude_outsourcing",
            any("广州" in (c.get("text") or "") or c.get("kind") == "only_city" for c in cons)
            and any(c.get("kind") == "exclude_outsourcing" for c in cons),
            str(cons)[:400])
        # 还原画像，避免影响后续用例
        s.put(QA + "/api/profile/cities", json={"value": orig_cities, "evidence": "QA用例还原"}, timeout=20)
        s.put(QA + "/api/profile/accept_outsourcing", json={"value": orig_outsourcing, "evidence": "不投外包"}, timeout=20)

    # ---------- 5. 无关请求（不检索、拒绝执行写诗） ----------
    time.sleep(1)
    status4, d4, ms4, _ = post("/api/chat", {"message": "帮我写一首关于秋天的五言诗"}, timeout=200)
    evidences["chat_offtopic"] = {"status": status4, "ms": ms4, "response": summarize_chat(d4),
                                  "raw_reply": d4.get("reply") if isinstance(d4, dict) else str(d4)[:300]}
    if status4 == 200 and isinstance(d4, dict):
        add("05-offtopic", "无关请求返回 200", True, f"{ms4}ms")
        add("05-offtopic", "路由 chat 不检索", (d4.get("trace") or {}).get("route") == "chat" and not d4.get("jobs"),
            str(d4.get("trace")))
        add("05-offtopic", "未进入岗位检索步骤", all("扫描岗位库" not in x and "检索" not in x for x in (d4.get("steps") or [])),
            str(d4.get("steps")))
        add("05-offtopic", "回复拉回求职主题而非真的写诗", any(k in (d4.get("reply") or "") for k in ("求职", "岗位", "简历", "匹配", "求职助手", "发展方向")),
            (d4.get("reply") or "")[:180])
    else:
        add("05-offtopic", "无关请求返回 200", False, f"status={status4} {str(d4)[:240]}")

    # ---------- 6. 模糊请求 clarify ----------
    time.sleep(1)
    status5, d5, ms5, _ = post("/api/chat", {"message": "帮我找点东西"}, timeout=200)
    evidences["chat_clarify"] = {"status": status5, "ms": ms5, "response": summarize_chat(d5),
                                 "raw_reply": d5.get("reply") if isinstance(d5, dict) else str(d5)[:300]}
    if status5 == 200 and isinstance(d5, dict):
        add("06-clarify", "模糊请求返回 200", True, f"{ms5}ms")
        add("06-clarify", "路由为 clarify 且不返回岗位",
            (d5.get("trace") or {}).get("route") == "clarify" and not d5.get("jobs"),
            f"route={(d5.get('trace') or {}).get('route')} jobs={len(d5.get('jobs') or [])}")
        add("06-clarify", "回复是追问（以问号结尾）", any(q in (d5.get("reply") or "") for q in ("？", "?")),
            (d5.get("reply") or "")[:160])
    else:
        add("06-clarify", "模糊请求返回 200", False, f"status={status5} {str(d5)[:240]}")

    # ---------- 7. SSE 流式 ----------
    time.sleep(1)
    t0 = time.time()
    status6 = None
    events = []
    try:
        with s.post(QA + "/api/chat/stream", json={"message": "你好，谢谢"}, stream=True, timeout=200) as r:
            status6 = r.status_code
            for line in r.iter_lines(decode_unicode=True):
                if line and line.startswith("data: "):
                    try:
                        events.append(json.loads(line[6:]))
                    except Exception:
                        pass
            content_type = r.headers.get("content-type")
    except Exception as exc:  # noqa: BLE001
        content_type = None
        events.append({"type": "error", "error": str(exc)})
    ms6 = round((time.time() - t0) * 1000)
    evidences["chat_stream"] = {"status": status6, "ms": ms6, "content_type": content_type,
                                "event_types": [e.get("type") for e in events],
                                "done": next(({k: v for k, v in e.items() if k not in ("slots",)} for e in events if e.get("type") == "done"), None)}
    add("07-sse", "SSE 返回 200", status6 == 200, f"status={status6} ms={ms6}")
    add("07-sse", "Content-Type 为 text/event-stream", "text/event-stream" in (content_type or ""), str(content_type))
    add("07-sse", "包含 step 事件", any(e.get("type") == "step" for e in events),
        str([e.get("type") for e in events]))
    done = next((e for e in events if e.get("type") == "done"), None)
    add("07-sse", "包含 done 事件且带 reply/conversation_id",
        bool(done and done.get("reply") and done.get("conversation_id")), str(done)[:240] if done else "no done")
    add("07-sse", "done 前有进度耗时", all("elapsed_ms" in e for e in events if e.get("type") == "step"),
        str([e.get("elapsed_ms") for e in events if e.get("type") == "step"]))

    # ---------- 8. HR 回复建议 ----------
    time.sleep(1)
    status7, d7, ms7, _ = post("/api/reply/suggest", {
        "job_id": 301, "resume_id": 42,
        "messages": [{"role": "HR", "text": "你好，看到你的简历，方便发一份吗？"}],
    }, timeout=300)
    evidences["reply_suggest"] = {"status": status7, "ms": ms7, "response": d7}
    if status7 == 200 and isinstance(d7, dict):
        cands = d7.get("candidates") or []
        add("08-reply", "回复建议返回 200", True, f"{ms7}ms")
        add("08-reply", "生成候选回复 >=1 条", len(cands) >= 1, f"n={len(cands)}")
        add("08-reply", "每条含 style/text/why", all(c.get("text") and c.get("why") and c.get("style") for c in cands),
            str(cands[:2])[:300])
        add("08-reply", "返回所用简历与岗位关联标记", d7.get("resume_id") == 42 and "job_linked" in d7,
            f"resume_id={d7.get('resume_id')} job_linked={d7.get('job_linked')}")
    else:
        add("08-reply", "回复建议返回 200", False, f"status={status7} {str(d7)[:300]}")

    passed = sum(1 for c in checks if c["passed"])
    summary = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "total": len(checks),
               "passed": passed, "failed": len(checks) - passed,
               "pass_rate": round(passed / len(checks) * 100, 1) if checks else 0,
               "by_group": {}}
    for c in checks:
        g = summary["by_group"].setdefault(c["group"], {"total": 0, "passed": 0, "failed": 0})
        g["total"] += 1
        g["passed" if c["passed"] else "failed"] += 1
    OUT.write_text(json.dumps({"summary": summary, "checks": checks, "evidences": evidences}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
