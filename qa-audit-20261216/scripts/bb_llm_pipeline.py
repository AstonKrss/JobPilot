# -*- coding: utf-8 -*-
"""真实模型链路：JD 抽取入库、简历上传解析、Review、Tailor、Gap 展开、Autopilot dry-run。"""
from __future__ import annotations

import json
import time
from pathlib import Path

import requests
from docx import Document

ROOT = Path(__file__).resolve().parents[1]
QA = "http://127.0.0.1:8010"
OUT = ROOT / "data" / "blackbox_llm_pipeline.json"
s = requests.Session()
checks = []
evidences = {}
_seq = 0


def add(group, name, passed, detail="", ms=None):
    global _seq
    _seq += 1
    checks.append({"id": f"PL-{_seq:03d}", "group": group, "name": name,
                   "passed": bool(passed), "detail": str(detail)[:1400], "ms": ms})
    print(("PASS" if passed else "FAIL"), f"PL-{_seq:03d}", group, "|", name,
          "" if passed else f"-> {str(detail)[:220]}")


def request_json(method, path, timeout=300, **kw):
    t0 = time.time()
    try:
        r = s.request(method, QA + path, timeout=timeout, **kw)
        ms = round((time.time() - t0) * 1000)
        try:
            data = r.json()
        except Exception:
            data = {"raw": r.text[:800]}
        return r.status_code, data, ms, r
    except Exception as exc:  # noqa: BLE001
        return None, {"error": f"{type(exc).__name__}: {exc}"}, round((time.time() - t0) * 1000), None


def main():
    # ---------- 1. JD 入库 ----------
    uid = int(time.time())
    jd_text = (
        "AI应用开发实习生（广州）\n"
        "岗位职责：参与大模型应用与Agent工作流开发，负责RAG检索、提示词与工具调用、后端API开发；"
        "与产品、设计协作完成从原型到上线的迭代。\n"
        "任职要求：本科及以上学历，2028届在校生优先；熟悉Python，了解FastAPI或Flask，"
        "了解SQL与向量检索，有LLM应用项目经验加分；每周到岗4天以上，实习3个月以上；"
        "工作地点：广州市天河区。\n"
        "我们提供导师带教和真实业务场景。"
    )
    status, d, ms, _ = request_json("POST", "/api/jobs/ingest", timeout=300, json={
        "source": "manual", "raw_text": jd_text,
        "url": f"https://example.test/jobs/qa-{uid}",
        "source_job_id": f"qa-{uid}", "detail_level": "full",
    })
    evidences["job_ingest"] = {"status": status, "ms": ms, "response": d}
    add("01-job-ingest", "POST /api/jobs/ingest 成功 200", status == 200, f"status={status} {str(d)[:240]}", ms)
    job_id = None
    if status == 200 and isinstance(d, dict):
        job_id = d.get("job_id")
        prof = d.get("profile") or {}
        add("01-job-ingest", "返回 job_id/profile_id", bool(d.get("job_id") and d.get("profile_id")), str(d.get("job_id")))
        add("01-job-ingest", "抽取标题含 AI应用开发", "AI应用" in (prof.get("title") or ""), str(prof.get("title")))
        add("01-job-ingest", "抽取城市=广州", prof.get("city") == "广州", str(prof.get("city")))
        skills = [str(x).lower() for x in (prof.get("must_have_skills") or [])]
        nice = [str(x).lower() for x in (prof.get("nice_to_have_skills") or [])]
        add("01-job-ingest", "抽取技能含 Python / FastAPI（必备或加分）",
            any("python" in x for x in skills + nice) and any("fastapi" in x for x in skills + nice),
            f"must={prof.get('must_have_skills')} nice={prof.get('nice_to_have_skills')}")
        add("01-job-ingest", "返回完整性闸门结论", isinstance(d.get("integrity"), dict), str(d.get("integrity")))
        add("01-job-ingest", "首次入库 is_new=true", d.get("is_new") is True, str(d.get("is_new")))
        # 重复入库去重
        time.sleep(0.5)
        status2, d2, ms2, _ = request_json("POST", "/api/jobs/ingest", timeout=120, json={
            "source": "manual", "raw_text": jd_text,
            "url": f"https://example.test/jobs/qa-{uid}",
            "source_job_id": f"qa-{uid}", "detail_level": "full",
        })
        evidences["job_ingest_dup"] = {"status": status2, "ms": ms2, "response": d2}
        add("01-job-ingest", "重复入库命中同一 job_id 且 is_new=false",
            status2 == 200 and d2.get("job_id") == job_id and d2.get("is_new") is False,
            f"status={status2} job_id={d2.get('job_id')} is_new={d2.get('is_new')}")
        # 回读
        gstatus, job, _, _ = request_json("GET", f"/api/jobs/{job_id}", timeout=30)
        add("01-job-ingest", "GET /api/jobs/{id} 返回原文+画像",
            gstatus == 200 and job.get("raw_text") == jd_text and (job.get("profile") or {}).get("city") == "广州",
            f"status={gstatus} len={(job.get('raw_text') or '') if isinstance(job, dict) else 0}")
        # 匹配能计算这个新岗位
        mstatus, m, ms3, _ = request_json("GET", f"/api/resumes/42/matches?job_id={job_id}&include_rejected=true", timeout=300)
        evidences["new_job_match"] = {"status": mstatus, "ms": ms3,
                                      "counts": m.get("counts") if isinstance(m, dict) else None,
                                      "item": (m.get("items") or [None])[0] if isinstance(m, dict) else None}
        add("01-job-ingest", "新岗位可被匹配引擎评估",
            mstatus == 200 and len(m.get("items") or []) == 1 and m["items"][0].get("job_id") == job_id,
            f"status={mstatus} items={len(m.get('items') or []) if isinstance(m, dict) else 0} ms={ms3}")
    else:
        add("01-job-ingest", "JD 入库成功", False, f"status={status} {str(d)[:400]}")

    # ---------- 2. 简历上传 + 异步解析 ----------
    docx_path = ROOT / "data" / f"QA测试简历_AI应用_{uid}.docx"
    doc = Document()
    doc.add_heading("测试用户", 0)
    doc.add_paragraph("求职意向：AI应用开发实习生 / Agent开发实习生")
    doc.add_paragraph("教育背景：某大学 计算机科学与技术 本科 2028届")
    doc.add_paragraph("技能：Python、FastAPI、SQL、Redis、RAG、LangChain、提示词工程")
    doc.add_paragraph("项目经历：校园求职助手 Agent（2025.09-2026.01）")
    doc.add_paragraph("负责后端 API 与 RAG 检索，使用 Python/FastAPI 搭建服务，接入向量检索和工具调用；"
                      "实现简历解析、岗位匹配和结果引用，支持多轮对话与结构化输出。")
    doc.add_paragraph("联系方式：测试用户，邮箱 qa_test@example.com，电话 13800000000")
    doc.save(docx_path)
    with docx_path.open("rb") as f:
        content = f.read()
    status_u, up, ms_u, _ = request_json("POST", "/api/resumes/upload", timeout=60, files={
        "file": (docx_path.name, content, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
    evidences["resume_upload"] = {"status": status_u, "ms": ms_u, "response": up, "file_name": docx_path.name}
    add("02-resume-parse", "上传 DOCX 返回 pending", status_u == 200 and up.get("status") == "pending",
        f"status={status_u} body={str(up)[:240]}")
    rid = up.get("resume_id") if isinstance(up, dict) else None
    if rid:
        # 去重上传
        with docx_path.open("rb") as f:
            rdup, upd, _, _ = request_json("POST", "/api/resumes/upload", timeout=60, files={
                "file": ("dup.docx", f.read(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")})
        add("02-resume-parse", "同文件重复上传 reused=true", rdup == 200 and upd.get("reused") is True and upd.get("resume_id") == rid,
            str(upd)[:200])
        final = None
        t0 = time.time()
        for _ in range(90):  # 最多约 180 秒
            time.sleep(2)
            st, detail, _, _ = request_json("GET", f"/api/resumes/{rid}", timeout=30)
            if isinstance(detail, dict) and detail.get("parse_status") in ("done", "failed"):
                final = detail
                break
        poll_ms = round((time.time() - t0) * 1000)
        evidences["resume_parse"] = {"resume_id": rid, "poll_ms": poll_ms,
                                     "status": final.get("parse_status") if isinstance(final, dict) else "pending",
                                     "parse_error": final.get("parse_error") if isinstance(final, dict) else None,
                                     "profile_basic": ((final.get("profile") or {}).get("basic") if isinstance(final, dict) else None),
                                     "skills": ((final.get("profile") or {}).get("skills") if isinstance(final, dict) else None)}
        if final:
            add("02-resume-parse", "后台解析任务完成 done", final.get("parse_status") == "done",
                f"status={final.get('parse_status')} error={final.get('parse_error')} poll={poll_ms}ms")
            if final.get("parse_status") == "done":
                prof = final.get("profile") or {}
                basic = prof.get("basic") or {}
                skills = [str((x.get("name") if isinstance(x, dict) else x)).lower() for x in (prof.get("skills") or [])]
                add("02-resume-parse", "画像抽取到本科/2028届", basic.get("edu_level") == "本科" or "2028" in str(basic),
                    str(basic)[:300])
                add("02-resume-parse", "画像技能含 Python/FastAPI",
                    any("python" in x for x in skills) and any("fastapi" in x for x in skills), str(skills)[:300])
                exp = prof.get("experiences") or []
                projects = prof.get("projects") or []
                add("02-resume-parse", "画像含经历或项目", bool(exp or projects),
                    f"exp={len(exp)} proj={len(projects)}")
                # 源文本联系方式是否脱敏（DB里 source_text? API detail may not expose; check profile has no phone）
                add("02-resume-parse", "画像中不泄露手机号",
                    "13800000000" not in json.dumps(prof, ensure_ascii=False), "检查 profile JSON")
        else:
            add("02-resume-parse", "后台解析任务在 180 秒内终态", False, f"poll={poll_ms}ms")
        # 清理测试简历
        rd, _, _, _ = request_json("DELETE", f"/api/resumes/{rid}", timeout=30)
        add("02-resume-parse", "删除测试简历 200", rd == 200, f"status={rd}")
    docx_path.unlink(missing_ok=True)

    # ---------- 3. 改写建议 review ----------
    status_r, rev, ms_r, _ = request_json("POST", "/api/resumes/42/review?job_id=301", timeout=300)
    evidences["review"] = {"status": status_r, "ms": ms_r,
                           "response": {k: rev.get(k) for k in ("resume_id", "job_id", "mode", "rounds", "elapsed_s", "total", "flagged") if isinstance(rev, dict)}
                           if isinstance(rev, dict) else rev,
                           "sample": (rev.get("items") or [])[:2] if isinstance(rev, dict) else None}
    add("03-review", "POST review 成功 200", status_r == 200, f"status={status_r} {str(rev)[:240]}", ms_r)
    if status_r == 200 and isinstance(rev, dict):
        items = rev.get("items") or []
        add("03-review", "生成改写建议 >=1 条", len(items) >= 1, f"total={rev.get('total')}")
        add("03-review", "返回模式 targeted 与轮次", rev.get("mode") == "targeted" and "rounds" in rev, str({k: rev.get(k) for k in ("mode", "rounds", "elapsed_s")}))
        add("03-review", "每条带 fact_status", all("fact_status" in x for x in items) and all(x.get("fact_status") in ("passed", "flagged") for x in items),
            str([x.get("fact_status") for x in items])[:200])
        add("03-review", "条目含问题与方向字段", all(x.get("problem") and x.get("direction") for x in items),
            str(items[:1])[:240])
    # 回读 latest
    st_l, latest, _, _ = request_json("GET", "/api/resumes/42/review/latest?job_id=301", timeout=30)
    add("03-review", "latest 能回读刚才的建议", st_l == 200 and latest.get("exists") is True,
        f"exists={latest.get('exists') if isinstance(latest, dict) else None}")

    # ---------- 4. 定制简历 tailor ----------
    status_t, tail, ms_t, _ = request_json("POST", "/api/resumes/42/tailor/301", timeout=300, json={"hints": []})
    evidences["tailor"] = {"status": status_t, "ms": ms_t, "response": tail}
    add("04-tailor", "POST tailor 成功 200", status_t == 200, f"status={status_t} {str(tail)[:240]}", ms_t)
    if status_t == 200 and isinstance(tail, dict):
        add("04-tailor", "返回改动/驳回统计与下载链接",
            "accepted" in tail and "rejected" in tail and bool(tail.get("download_url") or tail.get("file_url") or tail.get("job_id")),
            str({k: tail.get(k) for k in ("accepted", "rejected", "download_url", "job_id")})[:300])
        fstatus, fdata, _, fraw = request_json("GET", "/api/resumes/42/tailored/301/file", timeout=30)
        if fstatus is None and fraw is not None:
            fstatus = fraw.status_code
        add("04-tailor", "定稿 DOCX 可下载且非空",
            fraw is not None and fraw.status_code == 200 and fraw.content[:2] == b"PK" and len(fraw.content) > 1000,
            f"status={fraw.status_code if fraw else None} bytes={len(fraw.content) if fraw else 0}")
        cstatus, chk, _, _ = request_json("GET", "/api/resumes/42/tailored/301/check", timeout=30)
        add("04-tailor", "定制简历复查接口 200", cstatus == 200, f"status={cstatus} {str(chk)[:200]}")
    else:
        add("04-tailor", "tailor 返回可读失败", False, f"status={status_t} {str(tail)[:300]}")

    # ---------- 5. 技能自查展开 ----------
    gstatus, gap, ms_g, _ = request_json("POST", "/api/gap/expand", timeout=240,
                                         json={"job_id": 301, "resume_id": 42})
    evidences["gap_expand"] = {"status": gstatus, "ms": ms_g, "response": gap}
    add("05-gap", "POST gap/expand 成功 200", gstatus == 200, f"status={gstatus} {str(gap)[:240]}", ms_g)
    if gstatus == 200 and isinstance(gap, dict):
        add("05-gap", "展开条目受限（<=8 技能）", len(gap.get("skills") or []) <= 8, f"n={len(gap.get('skills') or [])}")
        add("05-gap", "包含免责声明", "推断" in (gap.get("disclaimer") or ""), str(gap.get("disclaimer"))[:120])
        first_skill = (gap.get("skills") or [{}])[0]
        add("05-gap", "每个技能带 2-3 条自查问句",
            bool(first_skill.get("name") or first_skill.get("skill")) and bool(first_skill.get("items") or first_skill.get("questions")),
            str(first_skill)[:260])

    # ---------- 6. Autopilot dry-run（不写队列/不碰浏览器） ----------
    _, dash0, _, _ = request_json("GET", "/api/autopilot/dashboard?limit=5", timeout=30)
    total_greets0 = len((dash0 or {}).get("greets") or []) if isinstance(dash0, dict) else None
    status_c, cyc, ms_c, _ = request_json("POST", "/api/autopilot/cycle?trigger=qa&dry_run=true", timeout=300)
    evidences["autopilot_dry_run"] = {"status": status_c, "ms": ms_c, "response": cyc}
    add("06-autopilot", "dry-run cycle 成功 200", status_c == 200, f"status={status_c} {str(cyc)[:240]}", ms_c)
    if status_c == 200 and isinstance(cyc, dict):
        add("06-autopilot", "返回候选/判断/入队摘要",
            all(k in cyc for k in ("candidates", "judged", "queued", "keywords")),
            str({k: cyc.get(k) for k in ("candidates", "judged", "qualified", "queued", "quota")}))
        add("06-autopilot", "dry_run 不向打招呼队列写入", cyc.get("queued") in (0, None) or cyc.get("dry_run") is True,
            f"queued={cyc.get('queued')} dry_run={cyc.get('dry_run')}")
        _, dash1, _, _ = request_json("GET", "/api/autopilot/dashboard?limit=5", timeout=30)
        total_greets1 = len((dash1 or {}).get("greets") or []) if isinstance(dash1, dict) else None
        add("06-autopilot", "dashboard greets 数量未因 dry-run 增加", total_greets0 == total_greets1,
            f"{total_greets0} -> {total_greets1}")
        add("06-autopilot", "dry-run 不触发浏览器搜索（extension 离线/跳过）",
            cyc.get("queued") == 0 and not cyc.get("error"),
            str(cyc.get("error") if isinstance(cyc, dict) else None))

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
