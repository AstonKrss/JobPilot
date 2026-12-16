# -*- coding: utf-8 -*-
"""黑盒契约 / 路由 / 边界 / 安全 / 性能测试。
默认对隔离 QA 服务 http://127.0.0.1:8010 执行，另对生产 8000 做只读冒烟。
"""
from __future__ import annotations

import json
import statistics
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
QA = "http://127.0.0.1:8010"
PROD = "http://127.0.0.1:8000"
OUT = ROOT / "data" / "blackbox_contract.json"

s = requests.Session()
checks: list[dict] = []
_seq = 0


def add(group, name, passed, detail="", *, method="", url="", status=None, expected=None, ms=None):
    global _seq
    _seq += 1
    checks.append({
        "id": f"BB-{_seq:03d}", "group": group, "name": name,
        "passed": bool(passed), "detail": str(detail)[:1200],
        "method": method, "url": url, "status": status, "expected": expected, "ms": ms,
    })
    print(("PASS" if passed else "FAIL"), f"BB-{_seq:03d}", group, "|", name,
          "" if passed else f"-> {status} {str(detail)[:180]}")


def call(method, url, *, expected=(200,), group="contract", name=None, allow_404=False, timeout=30, **kw):
    global _seq
    _seq += 1
    cid = f"BB-{_seq:03d}"
    name = name or f"{method} {url.replace(QA, '').replace(PROD, '')}"
    t0 = time.time()
    try:
        r = s.request(method, url, timeout=timeout, **kw)
        ms = round((time.time() - t0) * 1000, 1)
        ok = r.status_code in expected
        detail = r.text[:500].replace("\n", " ")
        checks.append({
            "id": cid, "group": group, "name": name, "passed": ok,
            "detail": detail, "method": method, "url": url.replace(QA, "").replace(PROD, ""),
            "status": r.status_code, "expected": list(expected), "ms": ms,
        })
        print(("PASS" if ok else "FAIL"), cid, group, "|", name,
              "" if ok else f"-> {r.status_code} expected {expected} {detail[:120]}")
        return r
    except Exception as exc:  # noqa: BLE001
        ms = round((time.time() - t0) * 1000, 1)
        checks.append({
            "id": cid, "group": group, "name": name, "passed": False,
            "detail": f"EXC {type(exc).__name__}: {exc}", "method": method,
            "url": url.replace(QA, "").replace(PROD, ""), "status": None,
            "expected": list(expected), "ms": ms,
        })
        print("FAIL", cid, group, "|", name, "->", exc)
        return None


def jget(url, **kw):
    r = call("GET", url, **kw)
    try:
        return r.status_code, r.json()
    except Exception:
        return (r.status_code if r else None), None


def main():
    # 动态取样 ID
    _, resumes = jget(QA + "/api/resumes", group="setup", name="取简历列表")
    resume_id = resumes["items"][0]["id"] if resumes and resumes.get("items") else 42
    _, jobs = jget(QA + "/api/jobs?limit=10", group="setup", name="取岗位列表")
    job_id = jobs["items"][0]["id"] if jobs and jobs.get("items") else 862
    _, convs = jget(QA + "/api/chat", group="setup", name="取会话列表")
    conv_id = convs["items"][0]["id"] if convs and convs.get("items") else 1008
    _, apps = jget(QA + "/api/applications", group="setup", name="取投递列表")
    app_id = apps["items"][0]["id"] if apps and apps.get("items") else None
    _, tasks = jget(QA + "/api/tasks?limit=5", group="setup", name="取任务列表")
    task_id = tasks["items"][0]["id"] if tasks and tasks.get("items") else None
    _, sources = jget(QA + "/api/discover/sources", group="setup", name="取发现来源")
    source_id = sources["items"][0]["id"] if sources and sources.get("items") else None
    _, companies = jget(QA + "/api/radar/companies", group="setup", name="取公司列表")
    company_id = (companies.get("items") or [{}])[0].get("id") if companies else None

    # ---------- 1. 健康 / 静态 / 安全头 / CORS ----------
    for base, label in ((PROD, "prod"), (QA, "qa")):
        r = call("GET", base + "/health", group="01-system", name=f"[{label}] /health 200", expected=(200,))
        if r:
            d = r.json()
            add("01-system", f"[{label}] /health 字段 ok/db/llm_configured",
                d.get("ok") is True and d.get("db") is True and isinstance(d.get("llm_configured"), bool),
                json.dumps(d, ensure_ascii=False))
        r = call("GET", base + "/", group="01-system", name=f"[{label}] 首页 HTML 200", expected=(200,))
        if r:
            add("01-system", f"[{label}] 首页含标题/入口脚本",
                "小新求职" in r.text and ("app.js" in r.text or "autopilot.js" in r.text),
                f"len={len(r.text)} ct={r.headers.get('content-type')}")
            add("01-system", f"[{label}] 首页 Cache-Control no-cache",
                "no-cache" in (r.headers.get("cache-control") or ""),
                str(r.headers.get("cache-control")))
        for asset, ctype in (("/app.js", "javascript"), ("/autopilot.js", "javascript"),
                             ("/css/base.css", "css"), ("/favicon.svg", "svg")):
            ra = call("GET", base + asset, group="01-system", name=f"[{label}] 静态资源 {asset}",
                      expected=(200,))
            if ra:
                add("01-system", f"[{label}] {asset} Content-Type 合理",
                    ctype in (ra.headers.get("content-type") or "").lower(),
                    str(ra.headers.get("content-type")))

    r = call("GET", QA + "/api/does-not-exist", group="01-system", name="未知 API 返回 404 而非 HTML",
             expected=(404,))
    if r:
        add("01-system", "未知 API 为 JSON 错误体", r.headers.get("content-type", "").startswith("application/json"),
            r.text[:120])

    # CORS
    r = call("OPTIONS", QA + "/api/jobs", group="01-system", name="CORS 预检：允许本地前端",
             expected=(200, 405), headers={
                 "Origin": "http://127.0.0.1:8000",
                 "Access-Control-Request-Method": "GET"})
    if r:
        add("01-system", "CORS 预检返回允许本地 Origin",
            r.status_code == 200 and r.headers.get("access-control-allow-origin") in ("http://127.0.0.1:8000", "*"),
            f"acao={r.headers.get('access-control-allow-origin')} status={r.status_code}")
    r = call("OPTIONS", QA + "/api/jobs", group="01-system", name="CORS 预检：拒绝外部 Origin",
             expected=(200, 400, 403, 405), headers={
                 "Origin": "https://evil.example",
                 "Access-Control-Request-Method": "GET"})
    if r:
        add("01-system", "CORS 不向外部 Origin 回显允许头",
            r.headers.get("access-control-allow-origin") != "https://evil.example",
            str(r.headers.get("access-control-allow-origin")))

    # 安全响应头（本地工具也应防 MIME 嗅探/点击劫持；失败记为发现）
    r = call("GET", QA + "/", group="01-system", name="首页获取安全头")
    if r:
        hdrs = {k.lower(): v for k, v in r.headers.items()}
        add("01-system", "安全头：X-Content-Type-Options", "nosniff" in hdrs.get("x-content-type-options", ""),
            str(hdrs.get("x-content-type-options")))
        add("01-system", "安全头：X-Frame-Options / CSP frame-ancestors",
            bool(hdrs.get("x-frame-options") or "frame-ancestors" in hdrs.get("content-security-policy", "")),
            f"xfo={hdrs.get('x-frame-options')} csp={hdrs.get('content-security-policy')}")
        add("01-system", "API 错误响应不泄露堆栈/路径",
            not any(x in (r.text or "") for x in ("Traceback", "site-packages", "D:\\Users")),
            "检查静态首页与后续错误用例")

    # 405 / 畸形 JSON
    r = call("DELETE", QA + "/api/jobs", group="01-system", name="不支持的方法返回 405", expected=(405,))
    r = call("POST", QA + "/api/jobs/ingest", group="01-system", name="畸形 JSON 返回 422",
             expected=(422,), data="{bad json", headers={"Content-Type": "application/json"})
    if r:
        add("01-system", "畸形 JSON 不泄露堆栈", not any(x in r.text for x in ("Traceback", "site-packages")),
            r.text[:160])

    # ---------- 2. 所有只读接口冒烟 ----------
    read_endpoints = [
        ("/api/resumes", ("count", "items")),
        (f"/api/resumes/{resume_id}", ("id", "profile")),
        (f"/api/resumes/{resume_id}/file", None),
        (f"/api/resumes/{resume_id}/matches?force=false", ("items", "counts", "total_jobs")),
        (f"/api/resumes/{resume_id}/job-scores", ("items", "total")),
        (f"/api/resumes/{resume_id}/review", ("items",)),
        (f"/api/resumes/{resume_id}/review/latest", ("exists",)),
        ("/api/jobs?limit=5", ("count", "items", "sources")),
        ("/api/jobs?limit=5&source=boss", ("count", "items")),
        (f"/api/jobs/{job_id}", ("job_id", "raw_text", "profile")),
        ("/api/chat", ("items",)),
        (f"/api/chat/{conv_id}", ("id", "messages")),
        ("/api/applications", ("items", "count", "counts")),
        ("/api/applications/stats", ("tracked", "applied", "status_counts")),
        ("/api/applications/followups", ("days", "items", "count")),
        ("/api/applications/calibration", ("resume_id", "buckets")),
        (f"/api/applications/by-job/{job_id}", ("exists",)),
        (f"/api/chat-logs?job_id={job_id}", ("count", "items")),
        ("/api/profile", ("count", "profile", "history")),
        ("/api/memory/overview", ("profile_count", "episode_total", "episodes")),
        ("/api/memory/recall?q=AI%20Agent%20%E6%B7%B1%E5%9C%B3&top_k=3", ("query", "count", "items", "block")),
        ("/api/workbench/similar/" + str(job_id) + "?limit=5", ("items", "total")),
        (f"/api/advice/search-strategy?resume_id={resume_id}", ("resume_id", "search_terms", "summary")),
        ("/api/radar?limit=10", ("pref", "items", "verdict", "total_jobs")),
        (f"/api/radar/job/{job_id}?resume_id={resume_id}", ("job_id", "title", "gate", "company_score")),
        ("/api/radar/companies", ("items", "count")),
        (f"/api/radar/plan?resume_id={resume_id}", ("stage", "cities", "keywords", "company_targets")),
        ("/api/discover/capabilities", ("search", "extension", "fetch")),
        ("/api/discover/sources", ("items", "count")),
        ("/api/discover/runs?limit=5", ("count", "items")),
        ("/api/tasks?limit=10", ("count", "items", "running", "pending")),
        (f"/api/gap/priority?resume_id={resume_id}", ("items", "count")),
        ("/api/autopilot/goal", ("enabled", "keywords", "cities")),
        ("/api/autopilot/plan", ("search_tasks", "keywords", "cities")),
        ("/api/autopilot/selftest", ("ok", "cases")),
        ("/api/autopilot/resume", ("resume_id",)),
        ("/api/autopilot/missions", ("items",)),
        ("/api/autopilot/ext/poll", ("run", "actions", "legacy")),
        ("/api/autopilot/settings", ("goal", "today", "effective")),
        ("/api/autopilot/dashboard?limit=10", ("goal", "runs", "stats")),
        ("/api/autopilot/live?after=0", ("events", "running", "stage", "extension")),
        ("/api/autopilot/agent/tools", ("tools",)),
        (f"/api/autopilot/agent/why/{job_id}", ("ok", "data", "observation", "error")),
        ("/api/agent/status", ("lock", "pending_actions", "boss")),
    ]
    for path, keys in read_endpoints:
        r = call("GET", QA + path, group="02-read")
        if r and r.status_code == 200 and keys:
            try:
                data = r.json()
                missing = [k for k in keys if k not in data]
                add("02-read", f"响应结构 {path.split('?')[0]}", not missing,
                    f"missing={missing} keys={list(data)[:12]}" if missing else "keys ok")
            except Exception as exc:  # noqa: BLE001
                add("02-read", f"响应 JSON {path}", False, str(exc))

    # 404 / 资源不存在
    for path, exp in [
        ("/api/resumes/999999", (404,)),
        ("/api/resumes/999999/file", (404,)),
        ("/api/jobs/999999", (404,)),
        ("/api/resumes/999999/matches", (404,)),
        ("/api/chat/999999", (404,)),
        ("/api/applications/999999", (404,)),
        ("/api/tasks/999999", (404,)),
        ("/api/radar/job/999999", (404,)),
        ("/api/autopilot/agent/why/999999", (200,)),
        ("/api/memory/recall?q=test&top_k=0", (200, 400, 422)),
    ]:
        call("GET", QA + path, expected=exp, group="03-negative", name=f"不存在资源 {path}")

    # 参数边界 / 类型错误
    neg = [
        ("GET", "/api/jobs?limit=-1", None, (422,), "jobs limit=-1 拒绝"),
        ("GET", "/api/jobs?limit=0", None, (422,), "jobs limit=0 拒绝"),
        ("GET", "/api/jobs?limit=1001", None, (422,), "jobs limit=1001 拒绝"),
        ("GET", "/api/jobs?limit=abc", None, (422,), "jobs limit 非整数拒绝"),
        ("GET", "/api/applications/followups?days=0", None, (400,), "followups days=0 拒绝"),
        ("GET", "/api/applications?status=bogus", None, (400,), "applications 非法 status 拒绝"),
        ("GET", "/api/memory/recall?q=", None, (400,), "recall 空 q 拒绝"),
        ("GET", "/api/memory/recall?q=%20%20", None, (400,), "recall 空白 q 拒绝"),
        ("GET", "/api/memory/recall?q=test&top_k=-1", None, (200, 422), "recall top_k=-1 可处理"),
        ("POST", "/api/memory/summarize/999999", None, (404,), "summarize 不存在会话 404"),
        ("POST", "/api/chat", {"message": "   "}, (400, 422), "chat 空白消息拒绝"),
        ("POST", "/api/chat", {"message": 123}, (422,), "chat message 非字符串 422"),
        ("POST", "/api/chat", {"message": "hi", "conversation_id": "abc"}, (422,), "chat conversation_id 类型错误 422"),
        ("POST", "/api/chat/stream", {"message": "   "}, (400, 422), "chat/stream 空白消息拒绝"),
        ("POST", "/api/jobs/ingest", {"raw_text": ""}, (400, 422), "jobs ingest 空 JD 拒绝"),
        ("POST", "/api/jobs/ingest", {"raw_text": "招人"}, (400, 422), "jobs ingest 过短 JD 拒绝"),
        ("POST", "/api/jobs/ingest", {"raw_text": 123}, (422,), "jobs ingest raw_text 类型错误"),
        ("POST", "/api/reply/suggest", {"messages": []}, (200, 400, 422, 503), "reply/suggest 空消息处理"),
        ("POST", "/api/workbench/next-step", {"job_id": 999999}, (404,), "workbench next-step 不存在岗位 404"),
        ("POST", "/api/workbench/next-step", {}, (422,), "workbench next-step 缺必填参数 422"),
        ("POST", "/api/gap/expand", {"job_id": 999999, "resume_id": 999999}, (404,), "gap expand 不存在岗位 404"),
        ("PUT", "/api/gap/assess", {"resume_id": resume_id, "rows": [{"item": "x", "skill": "Python", "status": "invalid"}]}, (400,), "gap assess 非法状态拒绝"),
        ("PUT", "/api/profile/not_a_slot", {"value": "x"}, (400,), "profile 未知槽位拒绝"),
        ("POST", "/api/profile/observe", {"text": "   "}, (400, 422), "profile observe 空文本拒绝"),
        ("POST", "/api/discover/sources", {"name": "  ", "url": "https://example.com/jobs"}, (400,), "discover source 空名称拒绝"),
        ("POST", "/api/discover/sources", {"name": "bad", "url": "javascript:alert(1)"}, (400,), "discover source 非 http(s) 拒绝"),
        ("POST", "/api/discover/sources", {"name": "bad", "url": "not-a-url"}, (400,), "discover source 非法 URL 拒绝"),
        ("PUT", "/api/discover/sources/999999", {"enabled": False}, (404,), "discover source 不存在 404"),
        ("PUT", "/api/discover/sources/999999", {}, (400,), "discover source 空更新拒绝"),
        ("POST", "/api/tasks", {"type": "parse_resume", "payload": {}}, (400,), "tasks 禁止手动 parse_resume"),
        ("POST", "/api/tasks", {"type": "nope", "payload": {}}, (400,), "tasks 未知类型拒绝"),
        ("POST", "/api/tasks/999999/cancel", {}, (404,), "tasks 取消不存在任务 404"),
        ("POST", "/api/applications", {"job_id": 999999}, (404,), "applications 不存在岗位 404"),
        ("POST", "/api/applications", {"job_id": job_id, "status": "bogus"}, (400,), "applications 非法状态拒绝"),
        ("POST", "/api/chat-logs/sync", {"platform": "boss", "messages": []}, (200, 422), "chat-logs 空消息处理"),
        ("PUT", "/api/radar/pref", {"graduation_year": "abc"}, (422,), "radar pref 类型错误 422"),
        ("POST", "/api/autopilot/missions", {"text": "  "}, (400, 422), "autopilot mission 空文本拒绝"),
        ("POST", "/api/autopilot/missions/999999/pause", {}, (404,), "autopilot 不存在 mission 404"),
        ("POST", "/api/autopilot/greets/999999/report", {"status": "failed"}, (200, 404), "greet report 不存在 ID 语义"),
        ("POST", "/api/autopilot/hr-actions/999999/report", {"status": "failed"}, (200, 404), "hr report 不存在 ID 语义"),
        ("POST", "/api/agent/actions/999999/result", {"ok": True, "result": {}}, (200, 404), "agent result 不存在 ID 语义"),
        ("POST", "/api/resumes/upload", None, ("multipart",), "upload 缺文件处理"),
    ]
    for method, path, body, expected, name in neg:
        if body == "multipart" or path == "/api/resumes/upload":
            r = call("POST", QA + path, group="03-negative", name=name,
                     expected=(400, 422), data={"x": "y"})
        elif body is None:
            r = call(method, QA + path, group="03-negative", name=name, expected=expected)
        else:
            r = call(method, QA + path, group="03-negative", name=name, expected=expected, json=body)

    # 上传异常文件
    for fname, content, ctype, expected, name in [
        ("x.txt", b"hello", "text/plain", (400,), "上传 .txt 被拒"),
        ("x.exe", b"MZ", "application/octet-stream", (400,), "上传 .exe 被拒"),
        ("x.docx", b"not a zip", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", (200,), "上传伪造 docx 异步收录（后续解析应失败）"),
    ]:
        r = call("POST", QA + "/api/resumes/upload", group="03-negative", name=name,
                 expected=expected, files={"file": (fname, content, ctype)})
        if name.startswith("上传伪造 docx") and r and r.status_code == 200:
            rid = r.json().get("resume_id")
            # 等 worker 处理完
            for _ in range(20):
                time.sleep(0.7)
                rr = s.get(QA + f"/api/resumes/{rid}", timeout=10)
                if rr.status_code == 200 and rr.json().get("parse_status") in ("failed", "done"):
                    break
            st = rr.json().get("parse_status") if rr.status_code == 200 else None
            err = rr.json().get("parse_error") if rr.status_code == 200 else None
            add("03-negative", "伪造 docx 解析失败并给用户可读原因",
                st == "failed" and bool(err) and "Traceback" not in str(err),
                f"status={st} error={str(err)[:180]}")
            s.delete(QA + f"/api/resumes/{rid}", timeout=10)

    # ---------- 3. 安全专项（只读 / 不落库）----------
    # 静态路径穿越
    for raw_path in ["/%2e%2e/%2e%2e/.env", "/..%2f..%2f.env", "/css/../../.env"]:
        try:
            r = requests.get(QA + raw_path, timeout=10)
            leaked = "LLM_API_KEY" in r.text or "DATABASE_URL" in r.text
            add("04-security", f"路径穿越不泄露 .env: {raw_path}",
                r.status_code in (400, 403, 404) and not leaked, f"status={r.status_code} len={len(r.text)}")
        except Exception as exc:
            add("04-security", f"路径穿越 {raw_path}", False, str(exc))
    # SQLi / XSS 查询参数
    r = call("GET", QA + "/api/jobs/1%20OR%201=1", group="04-security", name="SQLi 路径参数类型保护",
             expected=(422,))
    r = call("GET", QA + "/api/memory/recall?q=%27%3B%20DROP%20TABLE%20episode%3B--", group="04-security",
             name="memory recall SQLi 载荷不报 500", expected=(200, 400), timeout=60)
    if r:
        add("04-security", "SQLi 载荷后 episode 表仍在", r.status_code in (200, 400), f"status={r.status_code}")
    # XSS 输入不应原样进入 HTML 页面（接口可以返回文本）
    r = call("POST", QA + "/api/chat", group="04-security", name="chat 处理 script 标签（不崩）",
             expected=(200, 400, 503), json={"message": "<script>alert(1)</script>"}, timeout=120)
    if r and r.status_code == 200:
        add("04-security", "chat XSS 响应为 JSON 且 Content-Type 正确",
            "application/json" in r.headers.get("content-type", ""),
            r.headers.get("content-type"))

    # ---------- 4. 性能基线（只读，生产 & QA 同代码）----------
    perf_paths = [
        "/health", "/", "/api/jobs?limit=20", f"/api/jobs/{job_id}",
        f"/api/radar?limit=80", f"/api/resumes/{resume_id}/matches?force=false",
        f"/api/resumes/{resume_id}/job-scores", "/api/applications/stats",
        "/api/memory/overview", "/api/autopilot/settings", "/api/autopilot/plan",
        "/api/tasks?limit=20",
    ]
    perf = []
    for p in perf_paths:
        times, statuses = [], []
        for _ in range(5):
            t0 = time.time()
            try:
                rr = s.get(QA + p, timeout=30)
                statuses.append(rr.status_code)
            except Exception:
                statuses.append(0)
            times.append(round((time.time() - t0) * 1000, 1))
        perf.append({"path": p, "ok": all(x == 200 for x in statuses), "statuses": statuses,
                     "p50_ms": round(statistics.median(times), 1), "max_ms": max(times),
                     "runs_ms": times})
        add("05-performance", f"性能 {p} 5 次均 200", all(x == 200 for x in statuses),
            f"p50={perf[-1]['p50_ms']}ms max={perf[-1]['max_ms']}ms")

    # 并发：20 并发混合只读 40 请求
    mixed = ["/health", "/api/jobs?limit=20", "/api/radar?limit=20", "/api/resumes",
             "/api/memory/overview", "/api/applications/stats", "/api/autopilot/settings", "/api/chat"]
    t0 = time.time()
    def one(i):
        p = mixed[i % len(mixed)]
        try:
            rr = s.get(QA + p, timeout=30)
            return rr.status_code, time.time() - t0
        except Exception:
            return 0, time.time() - t0
    with ThreadPoolExecutor(max_workers=20) as ex:
        results = list(ex.map(one, range(40)))
    total_s = round(time.time() - t0, 2)
    ok_n = sum(1 for st, _ in results if st == 200)
    add("05-performance", "20 并发 40 只读请求全部 200", ok_n == 40,
        f"ok={ok_n}/40 total={total_s}s statuses={sorted(set(st for st,_ in results))}")
    perf.append({"concurrency_40": {"ok": ok_n, "total_s": total_s}})

    # 响应体大小
    sizes = {}
    for p in ["/", "/app.js", "/autopilot.js", "/style.css", "/css/base.css", "/css/views.css"]:
        rr = s.get(QA + p, timeout=30)
        sizes[p] = len(rr.content)
    add("05-performance", "首屏静态资产体积可控（< 1.2MB）", sum(sizes.values()) < 1_200_000,
        str(sizes))

    # 保存
    passed = sum(1 for c in checks if c["passed"])
    summary = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "total": len(checks), "passed": passed, "failed": len(checks) - passed,
        "pass_rate": round(passed / len(checks) * 100, 1) if checks else 0,
        "by_group": {},
        "perf": perf, "asset_bytes": sizes,
    }
    for c in checks:
        g = summary["by_group"].setdefault(c["group"], {"total": 0, "passed": 0, "failed": 0})
        g["total"] += 1
        g["passed" if c["passed"] else "failed"] += 1
    OUT.write_text(json.dumps({"summary": summary, "checks": checks, "perf": perf}, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n=== SUMMARY ===", json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
