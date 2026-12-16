"""参数 fuzz：MCP / API / 对话边界的非法输入全走一遍，断言「可以拒绝但不许崩」。

覆盖的边界（每条都是真实用户或外部 agent 可能打出来的）：
    ① 对话：空消息 / 纯空白 / 超长（6000 字）/ 控制字符
    ② 岗位：job_id=0 / -1 / 999999999 / limit=1 与 5000
    ③ 技能展开：job_id=-1 / resume_id=-1
    ④ 任务：未知 type / 白名单外 type / 越界 limit
    ⑤ 简历：不存在的 resume_id / reparse 不存在的简历

原则：4xx（明确的拒绝）= PASS；5xx 或连接崩溃 = FAIL。
任何 5xx 都说明「参数校验层有洞」，外部 agent 打出来就是事故。

用法：
    .venv/Scripts/python.exe scripts/check_fuzz.py   # 需要 FastAPI 服务（TestClient 进程内，无需起服务）
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[PASS] {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name}{(' — ' + detail) if detail else ''}")


def main() -> int:
    from fastapi.testclient import TestClient

    from app.main import app

    c = TestClient(app)

    def expect_4xx(method: str, path: str, body=None, name: str = "") -> None:
        try:
            r = c.request(method, path, json=body) if body is not None else c.request(method, path)
        except Exception as exc:  # noqa: BLE001
            check(f"{name or path} 不崩", False, f"抛异常 {type(exc).__name__}: {exc}")
            return
        ok = 400 <= r.status_code < 500
        check(f"{name or path} → {r.status_code}（4xx 明确拒绝）" if ok else f"{name or path} → {r.status_code}（应为 4xx）",
              ok, r.text[:120] if not ok else "")

    def expect_2xx(method: str, path: str, body=None, name: str = "") -> dict:
        r = c.request(method, path, json=body) if body is not None else c.request(method, path)
        ok = r.status_code == 200
        check(f"{name or path} → 200", ok, r.text[:120] if not ok else "")
        try:
            return r.json()
        except ValueError:
            return {}

    print("== ① 对话边界 ==")
    long_msg = "岗位" * 3000  # 6000 字
    expect_4xx("POST", "/api/chat", {"message": ""}, "空消息")
    expect_4xx("POST", "/api/chat", {"message": "   "}, "纯空白消息")
    # NUL 已在 handle_message 入口剥离（原来直接 500：PostgreSQL text 不接受 0x00）
    d = expect_2xx("POST", "/api/chat", {"message": "\x00\x01\x02正常请求"}, "控制字符消息（NUL 被剥离）")
    expect_2xx("POST", "/api/chat", {"message": long_msg}, "6000 字超长消息（优雅处理不拒绝）")
    d = expect_2xx("POST", "/api/chat", {"message": "正常", "conversation_id": -5}, "负数会话 id（当作新会话）")
    check("无效会话 id 回落为新会话", d.get("conversation_id", 0) > 0, str(d.get("conversation_id")))
    d = expect_2xx("POST", "/api/chat", {"message": "正常", "conversation_id": 999999999}, "不存在的会话 id（当作新会话）")
    check("不存在会话 id 回落为新会话", d.get("conversation_id", 0) > 0, str(d.get("conversation_id")))

    print("\n== ② 岗位边界 ==")
    expect_4xx("GET", "/api/jobs/0", name="job_id=0")
    expect_4xx("GET", "/api/jobs/-1", name="job_id=-1")
    expect_4xx("GET", "/api/jobs/999999999", name="job_id=超大")
    expect_4xx("GET", "/api/jobs?limit=0", name="limit=0")
    expect_4xx("GET", "/api/jobs?limit=5000", name="limit=5000 → 422 校验拒绝")
    d = expect_2xx("GET", "/api/jobs?limit=100", name="limit=100（正常）")
    expect_2xx("GET", "/api/jobs?source=unknown", name="未知 source 筛选（返回空列表）")
    expect_4xx("POST", "/api/jobs/ingest", {"source": "manual", "raw_text": "短"}, "JD 过短")
    expect_4xx("POST", "/api/jobs/ingest", {"source": "weibo", "raw_text": "这是一段足够长的 JD 文本，超过三十个字符的长度限制，用于测试来源校验是否正常工作。"}, "未知来源")

    print("\n== ③ 技能展开边界 ==")
    expect_4xx("POST", "/api/gap/expand", {"job_id": 0, "resume_id": 6}, "job_id=0")
    expect_4xx("POST", "/api/gap/expand", {"job_id": -1, "resume_id": 6}, "job_id=-1")
    expect_4xx("POST", "/api/gap/expand", {"job_id": 999999999, "resume_id": 6}, "job_id 不存在")
    expect_4xx("PUT", "/api/gap/assess", {"resume_id": 6, "rows": [{"item": "x", "skill": "y", "status": "非法状态"}]}, "非法自评状态")

    print("\n== ④ 任务边界 ==")
    expect_4xx("POST", "/api/tasks", {"type": "parse_resume"}, "白名单外 type（parse_resume）")
    expect_4xx("POST", "/api/tasks", {"type": "完全未知"}, "完全未知 type")
    expect_4xx("POST", "/api/tasks/999999999/cancel", name="取消不存在的任务 → 404")
    d = expect_2xx("GET", "/api/tasks?limit=5000", name="limit=5000（应被钳制）")
    check("tasks limit=5000 被钳制到 100", d.get("count", 0) <= 100, str(d.get("count")))

    print("\n== ⑤ 简历边界 ==")
    expect_4xx("GET", "/api/resumes/999999", name="简历不存在")
    expect_4xx("POST", "/api/resumes/999999/reparse", name="reparse 不存在的简历")
    d = expect_2xx("GET", "/api/resumes/999999/review/latest", name="review 不存在的简历（exists=false）")
    check("review 对不存在的简历返回 exists=false", d.get("exists") is False, str(d.get("exists")))
    expect_4xx("GET", "/api/resumes/999999/matches", name="matches 不存在的简历")

    print("\n== ⑥ 画像 / 记忆边界 ==")
    expect_4xx("POST", "/api/profile/observe", {"key": "not_a_slot", "value": "x"}, "未知画像槽位")
    expect_4xx("GET", "/api/memory/recall", name="缺 query 参数")

    total = PASS + FAIL
    print(f"\n{PASS}/{total} 通过")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
