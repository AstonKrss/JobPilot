# -*- coding: utf-8 -*-
"""确定性功能链路测试（不依赖模型；QA 隔离库 8010）。"""
from __future__ import annotations

import json
import subprocess
import time
import zipfile
from io import BytesIO
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
QA = "http://127.0.0.1:8010"
OUT = ROOT / "data" / "blackbox_functional.json"
PSQL = "D:/Anaconda/envs/rag-db/Library/bin/psql.exe"
DB = "ragjob_qa"

s = requests.Session()
checks = []
_seq = 0


def add(group, name, passed, detail="", status=None, ms=None):
    global _seq
    _seq += 1
    checks.append({"id": f"FN-{_seq:03d}", "group": group, "name": name,
                   "passed": bool(passed), "detail": str(detail)[:1200],
                   "status": status, "ms": ms})
    print(("PASS" if passed else "FAIL"), f"FN-{_seq:03d}", group, "|", name,
          "" if passed else f"-> status={status} {str(detail)[:200]}")


def req(method, path, *, expect=(200,), group="functional", name=None, timeout=60, **kw):
    global _seq
    _seq += 1
    t0 = time.time()
    try:
        r = s.request(method, QA + path, timeout=timeout, **kw)
        ms = round((time.time() - t0) * 1000, 1)
        ok = r.status_code in expect
        try:
            body = r.json()
        except Exception:
            body = None
        checks.append({"id": f"FN-{_seq:03d}", "group": group,
                       "name": name or f"{method} {path.split('?')[0]}",
                       "passed": ok, "detail": r.text[:600], "status": r.status_code,
                       "expected": list(expect), "ms": ms})
        print(("PASS" if ok else "FAIL"), f"FN-{_seq:03d}", group, "|",
              name or f"{method} {path}", "" if ok else f"-> {r.status_code} {r.text[:160]}")
        return r, body, ms
    except Exception as exc:  # noqa: BLE001
        ms = round((time.time() - t0) * 1000, 1)
        checks.append({"id": f"FN-{_seq:03d}", "group": group, "name": name or f"{method} {path}",
                       "passed": False, "detail": f"EXC {type(exc).__name__}: {exc}",
                       "status": None, "expected": list(expect), "ms": ms})
        print("FAIL", f"FN-{_seq:03d}", group, "|", name or path, "->", exc)
        return None, None, ms


def psql(sql):
    p = subprocess.run([PSQL, "-h", "127.0.0.1", "-p", "5433", "-U", "postgres",
                        "-d", DB, "-Atc", sql], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
    if p.returncode != 0:
        return None
    return p.stdout.strip()


def main():
    # ---------- 0. 初始状态 ----------
    _, prof0, _ = req("GET", "/api/profile?history_limit=200", group="00-setup", name="读取初始画像")
    _, apps0, _ = req("GET", "/api/applications", group="00-setup", name="读取初始投递")
    _, goal0, _ = req("GET", "/api/autopilot/goal", group="00-setup", name="读取初始 Autopilot 目标")
    _, settings0, _ = req("GET", "/api/autopilot/settings", group="00-setup", name="读取初始设置")
    _, radar0, _ = req("GET", "/api/radar?limit=5", group="00-setup", name="读取初始雷达")
    if not (prof0 and isinstance(prof0["profile"].get("cities", {}).get("value"), list)):
        add("00-setup", "初始 cities 为数组（前置条件）", False, str(prof0)[:200])
        return
    orig_cities = prof0["profile"]["cities"]["value"]
    orig_outsourcing = prof0["profile"]["accept_outsourcing"]["value"]
    orig_hist = len(prof0.get("history") or [])
    orig_apps_count = apps0.get("count") if apps0 else None

    # 边界探针（先做，发现真实 500）
    for path, label in [
        ("/api/profile?history_limit=-1", "profile history_limit=-1"),
        ("/api/profile?history_limit=0", "profile history_limit=0"),
        ("/api/gap/priority?limit=-1", "gap priority limit=-1"),
        ("/api/radar?limit=-1", "radar limit=-1"),
        ("/api/tasks?limit=-1", "tasks limit=-1"),
        ("/api/applications/calibration?resume_id=-1", "calibration resume_id=-1"),
    ]:
        r, _, _ = req("GET", path, expect=(200, 400, 422), group="01-boundary", name=label + " 不 500")
        if r:
            add("01-boundary", label + " 不泄露堆栈", not any(x in r.text for x in ("Traceback", "site-packages", "D:\\Users")),
                r.text[:200], status=r.status_code)

    # ---------- 1. 画像 CRUD ----------
    r, b, _ = req("PUT", "/api/profile/accept_outsourcing", group="02-profile", name="画像写入 accept_outsourcing=true",
                  json={"value": True, "evidence": "QA 自动化测试"})
    if r and r.status_code == 200:
        _, p, _ = req("GET", "/api/profile?history_limit=200", group="02-profile", name="回读画像")
        add("02-profile", "写入后画像值已更新", p["profile"]["accept_outsourcing"]["value"] is True,
            str(p["profile"].get("accept_outsourcing")))
        add("02-profile", "画像更新生成历史记录", len(p.get("history") or []) > orig_hist,
            f"history {orig_hist} -> {len(p.get('history') or [])}")
    req("PUT", "/api/profile/accept_outsourcing", group="02-profile", name="恢复 accept_outsourcing",
        json={"value": orig_outsourcing, "evidence": "不投外包"})

    req("PUT", "/api/profile/cities", group="02-profile", name="画像写入 cities=[广州,深圳]",
        json={"value": ["广州", "深圳"], "evidence": "QA测试"})
    _, p2, _ = req("GET", "/api/profile", group="02-profile", name="回读 cities")
    add("02-profile", "cities 写入生效", p2["profile"]["cities"]["value"] == ["广州", "深圳"],
        str(p2["profile"].get("cities")))
    # 类型错误（真实缺陷探针）
    r_bad, bad_body, _ = req("PUT", "/api/profile/cities", group="02-profile",
                             name="cities 错误类型（string）应拒绝",
                             json={"value": "not-a-list", "evidence": "QA类型测试"}, expect=(400, 422))
    # 无论是否接受都恢复
    req("PUT", "/api/profile/cities", group="02-profile", name="恢复 cities 原值",
        json={"value": orig_cities, "evidence": prof0["profile"]["cities"].get("evidence") or ""})
    _, p3, _ = req("GET", "/api/profile", group="02-profile", name="回读恢复后的 cities")
    add("02-profile", "cities 恢复为数组", p3["profile"]["cities"]["value"] == orig_cities,
        str(p3["profile"].get("cities")))

    r, pdel, _ = req("DELETE", "/api/profile/accept_outsourcing", group="02-profile", name="删除画像槽位")
    _, p4, _ = req("GET", "/api/profile", group="02-profile", name="回读删除后的画像")
    add("02-profile", "删除后槽位不存在", "accept_outsourcing" not in p4["profile"],
        str(list(p4["profile"].keys())))
    req("PUT", "/api/profile/accept_outsourcing", group="02-profile", name="恢复 accept_outsourcing",
        json={"value": orig_outsourcing, "evidence": "不投外包"})

    r, b, ms = req("POST", "/api/profile/observe", group="02-profile", name="observe 无信号文本不走模型",
                   json={"text": "今天天气不错，随便聊聊。"}, timeout=10)
    if b:
        add("02-profile", "无信号文本触发 triggered=false", b.get("triggered") is False,
            json.dumps(b, ensure_ascii=False)[:200])
        add("02-profile", "L0 预筛跳过耗时 < 2s", ms < 2000, f"{ms}ms")

    # ---------- 2. 投递跟踪生命周期 ----------
    _, jobs, _ = req("GET", "/api/jobs?limit=1000", group="03-application", name="取岗位全表")
    _, apps, _ = req("GET", "/api/applications", group="03-application", name="取投递表")
    applied_jobs = {x["job_id"] for x in (apps or {}).get("items", [])}
    target_job = next((x["id"] for x in (jobs or {}).get("items", []) if x["id"] not in applied_jobs), None)
    if target_job:
        r, created, _ = req("POST", "/api/applications", group="03-application", name="创建投递记录",
                            json={"job_id": target_job, "status": "applied", "note": "QA生命周期测试"})
        app_id = created.get("id") if isinstance(created, dict) else None
        if app_id:
            r2, dup, _ = req("POST", "/api/applications", group="03-application", name="重复创建幂等",
                             json={"job_id": target_job, "status": "applied"})
            add("03-application", "同岗位重复创建返回同一 id", dup and dup.get("id") == app_id,
                str(dup))
            _, detail, _ = req("GET", f"/api/applications/{app_id}", group="03-application", name="读取投递详情")
            add("03-application", "投递详情含岗位与时间线", detail and detail.get("job_id") == target_job and len(detail.get("timeline") or []) >= 1,
                str(detail)[:250])
            _, byjob, _ = req("GET", f"/api/applications/by-job/{target_job}", group="03-application", name="按岗位查投递")
            add("03-application", "by-job 返回 exists=true", byjob and byjob.get("exists") is True, str(byjob)[:200])
            _, stats1, _ = req("GET", "/api/applications/stats", group="03-application", name="创建后 stats")
            add("03-application", "创建后 tracked +1", stats1 and stats1.get("tracked") == (orig_apps_count or 0) + 1,
                f"tracked={stats1.get('tracked') if stats1 else None} orig={orig_apps_count}")
            r, upd, _ = req("PATCH", f"/api/applications/{app_id}", group="03-application", name="更新投递状态为 candidate",
                            json={"status": "candidate", "note": "先收藏"})
            if r and r.status_code == 200:
                _, detail2, _ = req("GET", f"/api/applications/{app_id}", group="03-application", name="读取时间线")
                add("03-application", "状态更新并追加时间线", detail2.get("status") == "candidate" and len(detail2.get("timeline") or []) >= 2,
                    f"status={detail2.get('status')} timeline={len(detail2.get('timeline') or [])}")
            r, _, _ = req("DELETE", f"/api/applications/{app_id}", group="03-application", name="删除测试投递")
            r, _, _ = req("GET", f"/api/applications/{app_id}", group="03-application", name="删除后读取 404", expect=(404,))
            _, stats2, _ = req("GET", "/api/applications/stats", group="03-application", name="删除后 stats")
            add("03-application", "删除后 tracked 恢复", stats2 and stats2.get("tracked") == orig_apps_count,
                f"tracked={stats2.get('tracked') if stats2 else None}")
        else:
            add("03-application", "创建投递返回 id", False, str(created))
    else:
        add("03-application", "找到未投递岗位用于测试", False, "无可用岗位")

    # ---------- 3. HR 聊天同步 + HR 请求人工确认 ----------
    title = f"QA测试岗位-{int(time.time())}"
    msgs = [
        {"role": "HR", "text": "你好，方便发一份简历吗？"},
        {"role": "我", "text": "好的，我马上发您。"},
        {"role": "HR", "text": "收到，明天下午方便面试吗？"},
    ]
    _, sync1, _ = req("POST", "/api/chat-logs/sync", group="04-chatlog", name="聊天记录首次同步",
                      json={"platform": "qa_test", "page_url": "https://example.test/chat",
                            "job_title": title, "messages": msgs})
    if sync1:
        add("04-chatlog", "首次同步 saved=3", sync1.get("saved") == 3, str(sync1))
        add("04-chatlog", "HR/我 新增数分开计数", sync1.get("added_hr") == 2 and sync1.get("added_me") == 1,
            str(sync1))
        add("04-chatlog", "last_hr 为最新 HR 消息", "面试" in (sync1.get("last_hr") or ""), str(sync1.get("last_hr")))
    _, sync2, _ = req("POST", "/api/chat-logs/sync", group="04-chatlog", name="相同消息重复同步",
                      json={"platform": "qa_test", "page_url": "https://example.test/chat",
                            "job_title": title, "messages": msgs})
    if sync2:
        add("04-chatlog", "重复同步 saved=0（去重）", sync2.get("saved") == 0 and sync2.get("added_hr") == 0,
            str(sync2))
    skel_id = psql("SELECT id FROM job WHERE source='manual' AND source_job_id LIKE 'chat:%' ORDER BY id DESC LIMIT 1;")
    if skel_id and skel_id.isdigit():
        _, logs, _ = req("GET", f"/api/chat-logs?job_id={skel_id}", group="04-chatlog", name="按骨架岗位读取聊天")
        add("04-chatlog", "聊天记录 3 条且角色顺序正确",
            logs and logs.get("count") == 3 and [x["role"] for x in logs["items"]] == ["HR", "我", "HR"],
            str(logs)[:260])
        # HR 请求进人工确认队列
        _, dash, _ = req("GET", "/api/autopilot/dashboard?limit=50", group="04-chatlog", name="读取 dashboard 查 HR 请求")
        hr_items = [x for x in ((dash or {}).get("hr_actions") or []) if x.get("job_title") == title]
        add("04-chatlog", "HR 请求（要简历/约面试）自动进入确认队列", len(hr_items) >= 1,
            f"matched={len(hr_items)} total={len((dash or {}).get('hr_actions') or [])}")
        if hr_items:
            hid = hr_items[0]["id"]
            r, dec, _ = req("POST", f"/api/autopilot/hr-actions/{hid}/decide", group="04-chatlog",
                            name="人工批准 HR 请求", json={"approve": True, "reply": "可以，我的简历已投递，明天下午方便。"})
            add("04-chatlog", "approve 后返回 ok", bool(dec and dec.get("ok")), str(dec))
            r, dec2, _ = req("POST", f"/api/autopilot/hr-actions/{hid}/decide", group="04-chatlog",
                             name="重复处理已决策 HR 请求返回 409", expect=(409,),
                             json={"approve": True, "reply": "重复"})
            _, claim_hr, _ = req("POST", "/api/autopilot/hr-actions/claim", group="04-chatlog",
                                 name="领取已批准 HR 请求")
            add("04-chatlog", "claim 返回 items 列表", claim_hr and isinstance(claim_hr.get("items"), list),
                str(claim_hr)[:200])
            r, rep, _ = req("POST", f"/api/autopilot/hr-actions/{hid}/report", group="04-chatlog",
                            name="回报 HR 请求已发送", json={"status": "sent"})
    else:
        add("04-chatlog", "同步自动建骨架岗位", False, "未查到骨架岗位")
    req("GET", "/api/chat-logs?job_id=1&limit=0", group="04-chatlog", name="chat-logs limit=0 拒绝 422", expect=(422,))
    req("GET", "/api/chat-logs", group="04-chatlog", name="chat-logs 缺 job_id 拒绝 422", expect=(422,))

    # ---------- 4. 简历文件 / 去重 / 默认切换 ----------
    r, file_bytes, _ = req("GET", "/api/resumes/1/file", group="05-resume", name="下载已有简历")
    if r and r.status_code == 200:
        add("05-resume", "简历下载有文件内容", len(r.content) > 1000, f"bytes={len(r.content)}")
        add("05-resume", "简历下载 Content-Disposition 带文件名", "filename=" in (r.headers.get("content-disposition") or ""),
            str(r.headers.get("content-disposition")))
        rup, upb, _ = req("POST", "/api/resumes/upload", group="05-resume", name="重复上传同一简历去重",
                          files={"file": ("dup_test.pdf", r.content, "application/pdf")}, timeout=60)
        add("05-resume", "同 hash 上传返回 reused=true 且同 id",
            upb and upb.get("reused") is True and upb.get("resume_id") == 1, str(upb))
    req("PUT", "/api/resumes/48/default", group="05-resume", name="切换默认简历为 48")
    _, lst, _ = req("GET", "/api/resumes", group="05-resume", name="回读简历列表")
    defaults = [x["id"] for x in (lst or {}).get("items", []) if x.get("is_default")]
    add("05-resume", "默认简历唯一且切到 48", defaults == [48], str(defaults))
    req("PUT", "/api/resumes/42/default", group="05-resume", name="恢复默认简历为 42")
    _, lst2, _ = req("GET", "/api/resumes", group="05-resume", name="回读简历列表")
    defaults2 = [x["id"] for x in (lst2 or {}).get("items", []) if x.get("is_default")]
    add("05-resume", "默认简历恢复为 42", defaults2 == [42], str(defaults2))
    req("DELETE", "/api/resumes/999999", group="05-resume", name="删除不存在简历 404", expect=(404,))
    req("POST", "/api/resumes/999999/reparse", group="05-resume", name="重解析不存在简历 404", expect=(404,))

    # ---------- 5. 匹配 / 放宽 / 雷达一致性 ----------
    r, m0, ms = req("GET", "/api/resumes/42/matches?force=false", group="06-match", name="读取匹配（缓存/首次）", timeout=180)
    if m0 and "counts" in m0:
        c = m0["counts"]
        add("06-match", "pass+confirm+reject = total_jobs", c.get("pass", 0) + c.get("confirm", 0) + c.get("reject", 0) == m0.get("total_jobs"),
            f"counts={c} total={m0.get('total_jobs')}")
        add("06-match", "默认列表不含 reject", all(x["decision"] != "reject" for x in (m0.get("items") or [])),
            f"items={len(m0.get('items') or [])}")
        add("06-match", "默认列表数量=pass+confirm", len(m0.get("items") or []) == c.get("pass", 0) + c.get("confirm", 0),
            f"items={len(m0.get('items') or [])} pass+confirm={c.get('pass', 0)+c.get('confirm', 0)}")
        add("06-match", "匹配返回 cached 标志", "cached" in m0, f"cached={m0.get('cached')}")
    else:
        add("06-match", "读取匹配返回结构", False, str(m0)[:200])

    r, mall, _ = req("GET", "/api/resumes/42/matches?include_rejected=true", group="06-match", name="含否决匹配", timeout=120)
    if mall and "counts" in mall:
        c = mall["counts"]
        add("06-match", "include_rejected=true 含 reject 条目",
            any(x["decision"] == "reject" for x in (mall.get("items") or [])),
            f"items={len(mall.get('items') or [])}")
        add("06-match", "含否决列表总数=total_jobs", len(mall.get("items") or []) == mall.get("total_jobs"),
            f"items={len(mall.get('items') or [])} total={mall.get('total_jobs')}")
        rej = next((x for x in (mall.get("items") or []) if x["decision"] == "reject"), None)
        add("06-match", "reject 条目身边带 checks 理由",
            bool(rej and rej.get("checks")), str(rej)[:200] if rej else "none")

    r, mj, _ = req("GET", "/api/resumes/42/matches?include_rejected=true&job_id=301", group="06-match", name="按单岗位过滤匹配")
    if mj:
        add("06-match", "job_id 过滤只返回目标岗位", len(mj.get("items") or []) == 1 and mj["items"][0]["job_id"] == 301,
            f"n={len(mj.get('items') or [])} ids={[x['job_id'] for x in (mj.get('items') or [])][:5]}")

    r, mcity, _ = req("GET", "/api/resumes/42/matches?target_cities=%E5%B9%BF%E5%B7%9E", group="06-match", name="指定城市匹配")
    if mcity and m0:
        add("06-match", "指定城市影响 counts", mcity.get("counts") != m0.get("counts"),
            f"guangzhou={mcity.get('counts')} default={m0.get('counts')}")

    r, rel, _ = req("POST", "/api/resumes/42/relaxations", group="06-match", name="放宽约束探索")
    if rel:
        add("06-match", "放宽返回 4 个维度", len(rel.get("variants") or []) == 4,
            str([v.get("dimension") for v in rel.get("variants") or []]))
        base_pass = (rel.get("base") or {}).get("pass")
        add("06-match", "放宽 base 与匹配 pass 一致", base_pass == (m0 or {}).get("counts", {}).get("pass"),
            f"base={base_pass} matches={(m0 or {}).get('counts', {}).get('pass')}")
        add("06-match", "每个放宽方案 pass_count >= base_pass",
            all(v.get("pass_count", 0) >= base_pass for v in rel.get("variants") or []),
            str([(v.get("dimension"), v.get("pass_count")) for v in rel.get("variants") or []]))

    r, radar, _ = req("GET", "/api/radar?limit=15", group="06-radar", name="雷达列表")
    if radar:
        gc = radar.get("grade_counts") or {}
        add("06-radar", "grade_counts 四项之和=total_jobs", sum(gc.values()) == radar.get("total_jobs"),
            f"grade={gc} total={radar.get('total_jobs')}")
        add("06-radar", "limit=15 生效", len(radar.get("items") or []) == min(15, radar.get("returned", 15)),
            f"items={len(radar.get('items') or [])} returned={radar.get('returned')}")
        top = (radar.get("items") or [None])[0]
        if top:
            rj, jd, _ = req("GET", f"/api/radar/job/{top['job_id']}?resume_id=42", group="06-radar", name="单岗位雷达判定")
            if jd:
                add("06-radar", "单岗位判定与列表同口径（grade）",
                    (jd.get("gate") or {}).get("grade") == (top.get("gate") or {}).get("grade"),
                    f"job={jd.get('gate')} list={top.get('gate')}")
                add("06-radar", "单岗位判定含公司分/理由", bool(jd.get("company_score")),
                    str(jd.get("company_score"))[:200])

    r, rb, _ = req("GET", "/api/radar?include_blocked=true&limit=10", group="06-radar", name="雷达显示已排除")
    if rb and radar:
        add("06-radar", "include_blocked=true 返回更多/含 blocked",
            len(rb.get("items") or []) >= len(radar.get("items") or []) if rb.get("limit") else True,
            f"n={len(rb.get('items') or [])}")

    _, plan, _ = req("GET", "/api/radar/plan?resume_id=42", group="06-radar", name="搜索计划")
    if plan:
        add("06-radar", "搜索计划城市来自画像", plan.get("cities") == orig_cities,
            f"cities={plan.get('cities')} profile={orig_cities}")
        add("06-radar", "搜索计划含关键词与公司目标", len(plan.get("keywords") or []) > 0 and len(plan.get("company_targets") or []) > 0,
            f"kw={len(plan.get('keywords') or [])} comp={len(plan.get('company_targets') or [])}")

    req("PUT", "/api/radar/companies/999999", group="06-radar", name="更新不存在公司 404", expect=(404,), json={"note": "x"})
    _, comps, _ = req("GET", "/api/radar/companies", group="06-radar", name="公司列表")
    if comps and comps.get("items"):
        cid = comps["items"][0]["id"]
        req("PUT", f"/api/radar/companies/{cid}", group="06-radar", name="公司空更新拒绝 400", expect=(400,), json={})

    # ---------- 6. 工作台下一步：8 条分支 ----------
    base_body = {"job_id": target_job or 862}
    branches = [
        ({"match_decision": "none"}, "先跑一次匹配", "none"),
        ({"match_decision": "reject"}, "建议放弃", "reject"),
        ({"match_decision": "confirm"}, "先确认岗位信息", "confirm"),
        ({"match_decision": "pass", "app_status": "none", "missed_skills": ["Kafka", "Redis"]}, "补 Kafka、Redis", "pass-missed"),
        ({"match_decision": "pass", "app_status": "none", "missed_skills": []}, "可以投了", "pass-clear"),
        ({"match_decision": "pass", "app_status": "applied", "chat_count": 0}, "主动打招呼", "applied-nochat"),
        ({"match_decision": "pass", "app_status": "applied", "chat_count": 2, "last_role": "HR"}, "HR 最新消息还没回", "applied-hr"),
        ({"match_decision": "pass", "app_status": "applied", "chat_count": 2, "last_role": "我"}, "等对方回复", "applied-me"),
    ]
    for extra, expected_action, label in branches:
        _, wb, _ = req("POST", "/api/workbench/next-step", group="07-workbench", name=f"下一步分支 {label}",
                       json={**base_body, **extra})
        add("07-workbench", f"分支 {label} -> {expected_action}",
            bool(wb and str(wb.get("action") or "").startswith(expected_action)), str(wb)[:240])

    # ---------- 7. 技能自查 ----------
    r, ex, ms = req("POST", "/api/gap/expand", group="08-gap", name="展开岗位技能（可使用缓存）", timeout=60,
                    json={"job_id": 382, "resume_id": 42})
    if r and r.status_code == 200 and ex:
        add("08-gap", "展开结果带免责声明", "推断" in (ex.get("disclaimer") or ""), str(ex.get("disclaimer"))[:120])
        add("08-gap", "展开技能数受焦虑控制（<=8）", len(ex.get("skills") or []) <= 8,
            f"skills={len(ex.get('skills') or [])} truncated={ex.get('truncated')}")
    elif r and r.status_code in (503, 502):
        add("08-gap", "展开失败时返回可读 5xx（模型限流）", False, f"status={r.status_code} {r.text[:200]}")

    item_text = f"QA_SELF_ASSESS_{int(time.time())}"
    r, a1, _ = req("PUT", "/api/gap/assess", group="08-gap", name="保存技能自评 can_explain",
                   json={"resume_id": 42, "rows": [{"item": item_text, "skill": "Python", "status": "can_explain"}]})
    add("08-gap", "保存自评返回 saved=1", a1 and a1.get("saved") == 1, str(a1))
    r, a2, _ = req("PUT", "/api/gap/assess", group="08-gap", name="重复保存同 item（upsert）",
                   json={"resume_id": 42, "rows": [{"item": item_text, "skill": "Python", "status": "never"}]})
    add("08-gap", "upsert 不新增行（saved=1）", a2 and a2.get("saved") == 1, str(a2))
    st = psql("SELECT status FROM skill_self_assess WHERE item='" + item_text + "' LIMIT 1;")
    add("08-gap", "自评状态已更新为 never", st == "never", str(st))
    _, pr, _ = req("GET", "/api/gap/priority?resume_id=42", group="08-gap", name="学习优先级聚合")
    add("08-gap", "优先级列表有排序与状态标签", pr and isinstance(pr.get("items"), list) and all("status_label" in x for x in pr.get("items", [])),
        str(pr)[:200])

    # ---------- 8. 官网发现来源 CRUD ----------
    src_url = f"https://example.com/qa-jobs-{int(time.time())}"
    r, sc, _ = req("POST", "/api/discover/sources", group="09-discover", name="新建发现来源",
                   json={"name": "QA测试来源", "url": src_url, "note": "自动测试"})
    sid = sc.get("id") if sc else None
    if sid:
        rdup, _, _ = req("POST", "/api/discover/sources", group="09-discover", name="重复来源 409", expect=(409,),
                         json={"name": "QA测试来源2", "url": src_url})
        rupd, _, _ = req("PUT", f"/api/discover/sources/{sid}", group="09-discover", name="停用来源并更新备注",
                         json={"enabled": False, "note": "QA测试已停用"})
        _, srcs, _ = req("GET", "/api/discover/sources", group="09-discover", name="回读来源列表")
        found = next((x for x in (srcs or {}).get("items", []) if x["id"] == sid), None)
        add("09-discover", "来源更新已反映到列表", bool(found and found["enabled"] is False and found["note"] == "QA测试已停用"),
            str(found)[:240])

    # ---------- 9. 任务队列 ----------
    r, tk, _ = req("POST", "/api/tasks", group="10-tasks", name="入队 match_rebuild（不存在简历，预期快速失败）",
                   json={"type": "match_rebuild", "payload": {"resume_id": 999999}})
    tid = tk.get("id") if tk else None
    if tid:
        final = None
        for _ in range(30):
            time.sleep(0.5)
            _, t, _ = req("GET", f"/api/tasks/{tid}", group="10-tasks", name="轮询任务状态")
            # 减少日志：仅记录最终态
            if t and t.get("status") in ("failed", "done", "cancelled"):
                final = t
                break
        add("10-tasks", "坏 payload 任务进入终态 failed 且记录 error",
            bool(final and final.get("status") == "failed" and final.get("error")),
            str(final)[:300] if final else "timeout")
        add("10-tasks", "任务尝试次数达到 max_attempts=2", bool(final and final.get("attempts") == 2),
            f"attempts={final.get('attempts') if final else None}")
        r, c, _ = req("POST", f"/api/tasks/{tid}/cancel", group="10-tasks", name="取消终态任务返回 ok=false")
        add("10-tasks", "取消终态任务不报错且 ok=false", c and c.get("ok") is False, str(c))

    # ---------- 10. Autopilot 确定性功能 ----------
    req("PUT", "/api/autopilot/goal", group="11-autopilot", name="daily_greet=81 拒绝 400", expect=(400,), json={"daily_greet": 81})
    req("PUT", "/api/autopilot/goal", group="11-autopilot", name="interval_min=10 拒绝 400", expect=(400,), json={"interval_min": 10})
    orig_min = goal0.get("min_fit") if goal0 else None
    r, g1, _ = req("PUT", "/api/autopilot/goal", group="11-autopilot", name="更新 min_fit=56",
                   json={"min_fit": 56})
    add("11-autopilot", "goal min_fit 更新为 56", g1 and g1.get("min_fit") == 56, str(g1)[:200] if g1 else "")
    req("PUT", "/api/autopilot/goal", group="11-autopilot", name="恢复 min_fit",
        json={"min_fit": orig_min if orig_min is not None else 55.0})
    _, g2, _ = req("GET", "/api/autopilot/goal", group="11-autopilot", name="回读 goal")
    add("11-autopilot", "goal 恢复原值", g2 and g2.get("min_fit") == orig_min, str(g2.get("min_fit") if g2 else None))

    r, st1, _ = req("PUT", "/api/autopilot/settings", group="11-autopilot", name="今日临时设置 daily_greet=5",
                    json={"scope": "today", "changes": {"daily_greet": 5}})
    add("11-autopilot", "今日临时设置生效 effective=5",
        bool(st1 and (st1.get("effective") or {}).get("daily_greet") == 5),
        str((st1 or {}).get("effective"))[:200])
    r, cl, _ = req("DELETE", "/api/autopilot/settings/today", group="11-autopilot", name="清除今日临时设置")
    add("11-autopilot", "清除后恢复长期上限", bool(cl and (cl.get("effective") or {}).get("daily_greet") != 5),
        str((cl or {}).get("effective"))[:200])
    req("PUT", "/api/autopilot/settings", group="11-autopilot", name="settings scope 非法 400", expect=(400,),
        json={"scope": "bogus", "changes": {}})

    _, stest, _ = req("GET", "/api/autopilot/selftest", group="11-autopilot", name="Autopilot 自检")
    if stest:
        add("11-autopilot", "selftest 9 项全部 PASS", stest.get("ok") is True and all(v == "PASS" for v in (stest.get("cases") or {}).values()),
            str(stest))

    # mission 生命周期（规则解析，不调模型）
    r, mc, _ = req("POST", "/api/autopilot/missions", group="11-autopilot", name="创建投递任务（规则解析）",
                   json={"text": "帮我投十个广州agent", "start": False}, timeout=30)
    mids = mc.get("ids") if mc else None
    add("11-autopilot", "任务解析出 1 个广州 agent 任务", bool(mids and len(mids) == 1 and mc["missions"][0]["city"] == "广州" and mc["missions"][0]["count"] == 10),
        str(mc)[:300])
    if mids:
        mid = mids[0]
        for action, expect_status in (("pause", "paused"), ("resume", "active"), ("cancel", "cancelled")):
            req("POST", f"/api/autopilot/missions/{mid}/{action}", group="11-autopilot", name=f"mission {action}")
            st_db = psql(f"SELECT status FROM autopilot_mission WHERE id={int(mid)};")
            if expect_status == "cancelled":
                # cancelled 不会出现在列表接口（设计如此），直接查库确认状态
                add("11-autopilot", f"mission 状态 -> {expect_status}", st_db == expect_status, str(st_db))
            else:
                _, ml, _ = req("GET", "/api/autopilot/missions", group="11-autopilot", name="回读任务状态")
                m = next((x for x in (ml or {}).get("items", []) if x["id"] == mid), None)
                add("11-autopilot", f"mission 状态 -> {expect_status}", bool(m and m.get("status") == expect_status),
                    str(m.get("status") if m else st_db))
        req("POST", f"/api/autopilot/missions/{mid}/bogus", group="11-autopilot", name="mission 非法 action 400", expect=(400,))
    req("POST", "/api/autopilot/missions/999999/pause", group="11-autopilot",
        name="mission 不存在 ID 应返回 404", expect=(404,))

    # 今日暂停时 claim 不发任务
    req("PUT", "/api/autopilot/settings", group="11-autopilot", name="今日暂停 Autopilot",
        json={"scope": "today", "changes": {"enabled": False}})
    _, clm, _ = req("POST", "/api/autopilot/greets/claim", group="11-autopilot", name="暂停时领取任务", json={"limit": 1})
    add("11-autopilot", "暂停时 claim 返回空并说明原因", bool(clm and clm.get("items") == [] and clm.get("note")),
        str(clm)[:200])
    req("DELETE", "/api/autopilot/settings/today", group="11-autopilot", name="恢复 Autopilot 启用")

    req("POST", "/api/autopilot/greets/review", group="11-autopilot", name="review 空 ids 400", expect=(400,),
        json={"ids": [], "action": "approve"})
    req("POST", "/api/autopilot/greets/review", group="11-autopilot", name="review 非法 action 400", expect=(400,),
        json={"ids": [1], "action": "bogus"})
    req("POST", "/api/autopilot/greets/review", group="11-autopilot", name="review 话术过短 400", expect=(400,),
        json={"ids": [1], "action": "approve", "message": "hi"})
    req("POST", "/api/autopilot/greets/999999/report", group="11-autopilot", name="greet report 不存在 404", expect=(404,),
        json={"status": "failed"})
    req("POST", "/api/autopilot/hr-actions/999999/report", group="11-autopilot", name="hr report 不存在仍 ok（记录语义）",
        json={"status": "failed"})

    # 事件流
    unique_evt = f"QA事件-{int(time.time())}"
    req("POST", "/api/autopilot/ext/progress", group="11-autopilot", name="上报实时进度",
        json={"text": unique_evt, "stage": "QA测试", "level": "info", "data": {"qa": True}})
    _, live, _ = req("GET", "/api/autopilot/live?after=0", group="11-autopilot", name="读取实时流")
    if live:
        add("11-autopilot", "实时流包含刚上报事件",
            any(e.get("text") == unique_evt and e.get("stage") == "QA测试" for e in (live.get("events") or [])),
            f"events={len(live.get('events') or [])}")
        add("11-autopilot", "live 返回 quota/extension/last_run",
            all(k in live for k in ("quota", "extension", "last_run", "boss")), str(list(live.keys())))
    _, live2, _ = req("GET", "/api/autopilot/live?after=999999999", group="11-autopilot", name="live 增量游标")
    add("11-autopilot", "after 大于最大 id 返回空事件", live2 and live2.get("events") == [], str(live2)[:160])

    _, dash, _ = req("GET", "/api/autopilot/dashboard?limit=20", group="11-autopilot", name="Dashboard")
    if dash:
        add("11-autopilot", "dashboard 含 goal/effective/stats/greets/runs/extension",
            all(k in dash for k in ("goal", "effective", "stats", "greets", "runs", "hr_actions", "extension", "missions")),
            str(list(dash.keys())))
    _, tools, _ = req("GET", "/api/autopilot/agent/tools", group="11-autopilot", name="Agent 工具清单")
    if tools:
        names = [t["name"] for t in tools.get("tools", [])]
        add("11-autopilot", "Agent 工具清单 11 个且含风险/需确认元数据",
            len(names) == 11 and all("risk" in t and "needs_user" in t for t in tools["tools"]),
            str(names))
        add("11-autopilot", "危险发送动作标记 needs_user=true（boss_reply_hr）",
            any(t["name"] == "boss_reply_hr" and t["needs_user"] is True for t in tools["tools"]),
            str([t for t in tools["tools"] if "reply" in t["name"]]))
    _, astat, _ = req("GET", "/api/agent/status", group="11-autopilot", name="Agent 状态")
    if astat:
        add("11-autopilot", "Agent status 含 lock/pending_actions/boss",
            all(k in astat for k in ("lock", "pending_actions", "boss")), str(astat)[:200])
    _, poll, _ = req("GET", "/api/autopilot/ext/poll", group="11-autopilot", name="扩展轮询")
    add("11-autopilot", "ext/poll 含 run/actions/legacy 布尔",
        bool(poll and isinstance(poll.get("run"), bool) and isinstance(poll.get("actions"), bool) and isinstance(poll.get("legacy"), bool)),
        str(poll))
    r_risk, rk, _ = req("POST", "/api/autopilot/ext/risk", group="11-autopilot", name="非 boss 平台风险上报",
                        json={"platform": "qa_test_platform", "note": "QA测试"})
    add("11-autopilot", "风险上报返回 ok", bool(rk and rk.get("ok")), str(rk)[:160])

    # ---------- 11. Tailor 已有文件下载与复查 ----------
    r, tb, _ = req("GET", "/api/resumes/42/tailored/19/file", group="12-tailor", name="下载已有定制简历")
    if r and r.status_code == 200:
        add("12-tailor", "定制简历是有效 DOCX", r.content[:2] == b"PK" and len(r.content) > 1000,
            f"bytes={len(r.content)}")
        try:
            z = zipfile.ZipFile(BytesIO(r.content))
            xml = z.read("word/document.xml").decode("utf-8", "ignore")
            add("12-tailor", "DOCX 可读且正文非空", "w:t" in xml and len(xml) > 1000,
                f"xml_len={len(xml)}")
        except Exception as exc:  # noqa: BLE001
            add("12-tailor", "DOCX 可打开", False, str(exc))
    _, chk, _ = req("GET", "/api/resumes/42/tailored/19/check", group="12-tailor", name="定制简历自检")
    add("12-tailor", "自检返回结果结构", bool(chk and isinstance(chk, dict)),
        str(chk)[:220])
    req("GET", "/api/resumes/42/tailored/301/file", group="12-tailor", name="不存在定制文件 404", expect=(404,))
    req("GET", "/api/resumes/42/tailored/301/check", group="12-tailor", name="不存在定制自检 404", expect=(404,))

    # ---------- 12. 选项/最新建议等只读补充 ----------
    _, sug, _ = req("GET", "/api/resumes/42/review/latest", group="13-misc", name="最近改写建议")
    add("13-misc", "latest review 返回 exists/resume_id", bool(sug and "exists" in sug and sug.get("resume_id") == 42),
        str(sug)[:160])
    _, rev, _ = req("GET", "/api/resumes/42/review?limit=5", group="13-misc", name="改写建议历史")
    add("13-misc", "review 历史返回 items 列表", bool(rev and isinstance(rev.get("items"), list)), str(rev)[:160])
    _, adv, _ = req("GET", "/api/advice/search-strategy?resume_id=42", group="13-misc", name="搜索策略建议")
    if adv:
        add("13-misc", "搜索策略有搜索词且带来源解释", bool(adv.get("search_terms")) and all("term" in x for x in adv.get("search_terms", [])),
            str((adv.get("search_terms") or [])[:2]))
    _, cal, _ = req("GET", "/api/applications/calibration", group="13-misc", name="打分校准")
    add("13-misc", "校准接口诚实返回 buckets/note", bool(cal and "buckets" in cal), str(cal)[:180])
    _, fu, _ = req("GET", "/api/applications/followups?days=1", group="13-misc", name="跟进提醒 days=1")
    add("13-misc", "followups 返回 days/count/items", bool(fu and fu.get("days") == 1 and isinstance(fu.get("items"), list)),
        str(fu)[:160])

    # 保存
    passed = sum(1 for c in checks if c["passed"])
    summary = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "total": len(checks),
               "passed": passed, "failed": len(checks) - passed,
               "pass_rate": round(passed / len(checks) * 100, 1) if checks else 0, "by_group": {}}
    for c in checks:
        g = summary["by_group"].setdefault(c["group"], {"total": 0, "passed": 0, "failed": 0})
        g["total"] += 1
        g["passed" if c["passed"] else "failed"] += 1
    OUT.write_text(json.dumps({"summary": summary, "checks": checks}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
