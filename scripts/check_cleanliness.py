"""聊天记录与 HR 动作的数据洁净度回归（2026-12-17；2026-12-18 复核补反例）。

覆盖 2026-12-16/17/18 真实数据暴露的污染问题：
  1. 平台系统提示被当成 HR 消息 → 建了 hr_action
     （「【求职护航提示】您正在沟通工程师、技术开发类岗位…付费培训…」）
  2. 聊天页区块标题被当成岗位标题
     （「你与该职位竞争者PK情况」→ 30 条 chat_log、2 条 hr_action 挂错岗位）
  3. hr_action 一直 claimed 不回执（id=1 从 12-16 卡到 12-17）
  4. 平台默认招呼语被读成 HR 回复（2026-12-18）
  5. 上一轮修法本身太宽：所有【...】都被当平台通知、任意「可以占用您一点时间」
     都被当自己的默认招呼语、UI 区块词仍能通过标题校验、12 字前缀撞车
     → 这一轮补的反例（复核 P0-1/P0-2/P0-3/P1-4/P1-5/P1-6/P1-7）

前 7 组是纯函数/无副作用断言；第 8 组需要数据库（不可用时跳过），
用 QA 库跑，跑完精确还原。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

passed = 0
failures: list[str] = []


def ok(cond: bool, name: str, detail: str = "") -> None:
    global passed
    if cond:
        passed += 1
        print(f"PASS  {name}")
    else:
        failures.append(name + (f" — {detail}" if detail else ""))
        print(f"FAIL  {name}" + (f" — {detail}" if detail else ""))


def part_platform_notice() -> None:
    from app.autopilot import store as st

    notices = [
        "【求职护航提示】您正在沟通工程师、技术开发类岗位，无相关技能者寻找此类岗位需要注意：若企业方提供培训，可能会出现无薪学习或付费学习的情况",
        "【系统提示】您与对方沟通中请勿转账",
        "温馨提示：求职过程中请注意保护个人及财产安全",
        "平台提示：请勿相信任何付费培训",
        "【平台通知】请勿向招聘方支付任何费用",
    ]
    for t in notices:
        ok(st.is_platform_notice(t), f"平台提示被识别：{t[:22]}")
        ok(st.classify_hr_reply(t) is None, f"平台提示不进 hr_action 队列：{t[:22]}")

    hrm = [
        "你好呀~方便发一份你的简历过来吗？",
        "明天下午方便面试吗？",
        # 2026-12-18 复核 P0-1：HR 用方括号模板的正常消息不能误杀
        "【面试邀请】明天下午3点方便视频面试吗？",
        "【简历】已收到，谢谢",
        "【急招】Java开发，欢迎沟通",
        "【岗位亮点】双休、五险一金、项目奖金",
        # 没有闭合 】 的 【... 也不能误杀（原 find()==-1 恒 ≤16）
        "【面试邀请 明天下午三点视频面试可以吗",
    ]
    for t in hrm:
        ok(not st.is_platform_notice(t), f"正常 HR 消息不被误判：{t[:22]}")
        ok(st.classify_hr_reply(t) is not None, f"正常 HR 消息仍会入队列：{t[:22]}")


def part_platform_auto_greeting() -> None:
    """BOSS 自动替我们发出的默认招呼语不是 HR 回复（2026-12-18 实测）。"""
    from app.autopilot import store as st

    template = "您好，可以占用您一点时间，我想进一步了解一下这个职位[愉快]"
    ok(st.is_platform_auto_greeting(template), "默认招呼语被识别为平台自动发出的")
    ok(st.is_platform_auto_greeting("您好，可以占用您一点时间，我想进一步了解一下这个职位"),
       "无表情后缀的默认招呼语也能识别")
    ok(not st.is_platform_auto_greeting("你好呀~方便发一份你的简历过来吗？"),
       "真正的 HR 消息不被误判为默认招呼语")
    ok(not st.is_platform_auto_greeting("明天下午方便面试吗？"), "真 HR 面试邀约不被误判")
    # 2026-12-18 复核 P0-2：HR 的礼貌问句不能被当默认招呼语
    ok(not st.is_platform_auto_greeting("可以占用您一点时间，先了解一下您的项目经历吗？"),
       "HR 的「可以占用您一点时间，先了解…」不被误判")
    ok(not st.is_platform_auto_greeting("您好，可以占用您一点时间吗？"),
       "HR 的「可以占用您一点时间吗？」不被误判")


def part_title_filter() -> None:
    from app.autopilot import store as st

    bad = ["你与该职位竞争者PK情况", "猜你喜欢", "相关推荐", "竞争力分析", "",
           "为你推荐", "热门职位",
           # 2026-12-18 复核 P0-3：这些 UI 区块词原来全都通过
           "职位详情", "任职要求", "沟通记录", "工作地点", "举报该职位",
           "聊天记录", "查看详细分析", "BOSS直聘",
           # 2026-12-18 生产实测：附件文件名被当岗位标题
           "软件工程师.pdf", "附件简历.docx", "简历.PDF"]
    for t in bad:
        ok(not st.is_valid_chat_title(t), f"区块标题/文件名被拒：{t!r}")

    good = ["AI Agent 工程师实习生", "Java后端开发实习生", "电控软件测试员", "AI应用开发（后端/数据方向）",
            # 含「详情/记录」等字样但确实是岗位名的不能误杀
            "技术文档工程师", "详情页运营专员"]
    for t in good:
        ok(st.is_valid_chat_title(t), f"正常岗位标题通过：{t!r}")

    # 聊天页 UI 噪音不是 HR 对话（2026-12-18 生产实测生成了假 hr_action）
    from app.autopilot import chat_rules

    for t in ("查看详细分析", "附件简历请求已发送", "点击预览附件简历",
              "对方已同意，您的附件简历已发送给对方", "对方已查看了您的附件简历"):
        ok(chat_rules.is_ui_noise(t), f"UI 噪音识别：{t}")
    for t in ("有团餐，自费3.5元一顿", "Hello，方镇涛，看了你的简历", "数据库SQL、Linux服务器这些熟悉吗"):
        ok(not chat_rules.is_ui_noise(t), f"正常 HR 消息不被当 UI 噪音：{t}")


def part_hr_reply_classification() -> None:
    from app.autopilot import store as st

    ok(st.classify_hr_reply("你好呀~方便发一份你的简历过来吗？") == "resume", "要简历 → resume")
    ok(st.classify_hr_reply("明天下午方便面试吗？") == "interview", "面试 → interview")
    ok(st.classify_hr_reply("加个微信聊吧") == "wechat", "微信 → wechat")
    ok(st.classify_hr_reply("很抱歉，您的经历与我们岗位匹配度有限") is None, "拒绝不算 HR 待办")
    ok(st.classify_hr_reply("这个岗位是什么情况？") == "reply", "普通沟通 → reply")
    ok(st.classify_hr_reply("【面试邀请】明天下午3点方便视频面试吗？") == "interview",
       "【面试邀请】仍能进面试分类（P0-1 回归）")


def part_our_message_exact() -> None:
    """2026-12-18 复核 P1-4：自己的话术只能整句匹配，不能前 12 字相同就算。"""
    from app.api import chat_logs
    from app.autopilot import store as st

    own = {"您好，我看到贵司在招AI工程师，方便发简历给您吗"}
    ok(not chat_logs._looks_like_our_message(
        "您好，我看到贵司在招AI工程师，请问还在招吗", own, st),
        "前 12 字相同的 HR 回复不被判成自己发的")
    ok(chat_logs._looks_like_our_message(
        "您好，我看到贵司在招AI工程师，方便发简历给您吗", own, st),
        "整句相同才判成自己发的")
    # 空白/标点/表情差异不算不同句
    ok(chat_logs._looks_like_our_message(
        "您好，我看到贵司在招AI工程师，方便发简历给您吗！", own, st),
        "句尾标点差异仍算同一句")
    ok(chat_logs._looks_like_our_message(
        "您好，可以占用您一点时间，我想进一步了解一下这个职位[愉快]", set(), st),
        "平台默认招呼语（无 own_messages）判成自己发的")
    ok(not chat_logs._looks_like_our_message("您好，可以占用您一点时间吗？", set(), st),
       "HR 的礼貌问句不判成自己发的")


def part_login_only() -> None:
    """2026-12-17：login 只停本轮不记风控冷却。复核 P2-10 补断言。"""
    from app.agent.runtime import _is_login_only

    ok(_is_login_only({"ok": False, "error": "login"}), "纯 login 失败 → 只是未登录")
    ok(_is_login_only({"ok": False, "error": "请登录后查看"}), "「请登录」→ 只是未登录")
    ok(not _is_login_only({"ok": False, "error": "captcha"}), "captcha 不是登录问题")
    ok(not _is_login_only({"ok": False, "error": "login 验证异常"}), "带验证/异常字样的不算纯登录")
    ok(not _is_login_only({"ok": False, "error": "no_button"}), "其它错误不算登录")


def part_rules_single_source() -> None:
    """P2-9：扩展 rules.js 必须与后端 chat_rules.py 完全一致。"""
    from app.autopilot import chat_rules

    target = ROOT / "extension" / "rules.js"
    have = target.read_text(encoding="utf-8") if target.exists() else ""
    ok(bool(have), "extension/rules.js 存在")
    ok(have == chat_rules.extension_rules_js(),
       "extension/rules.js 与 backend/app/autopilot/chat_rules.py 一致（改后端后跑 sync_extension_rules.py）")
    # store.py / chat.js 里不能再留独立词表（注释里提到历史文案不算）
    def _code(text: str) -> str:
        return "\n".join(
            line for line in text.splitlines()
            if not line.strip().startswith(("#", "//", "*", "/*"))
        )

    src = _code((ROOT / "backend" / "app" / "autopilot" / "store.py").read_text(encoding="utf-8"))
    ok("竞争者PK情况" not in src, "store.py 不再重复维护标题黑名单")
    ok("可以占用您一点时间" not in src, "store.py 不再重复维护默认招呼语文案")
    js = _code((ROOT / "extension" / "chat.js").read_text(encoding="utf-8"))
    ok("竞争者PK情况" not in js, "chat.js 不再重复维护标题黑名单")
    ok("可以占用您一点时间" not in js, "chat.js 不再重复维护默认招呼语文案")
    ok("TITLE_BLOCKLIST" not in js, "chat.js 的标题过滤走 rules.js（不再本地维护 TITLE_BLOCKLIST）")


def part_db() -> None:
    """需要数据库的断言（QA 库）。不可用就跳过；跑完精确还原。

    只在 QA 库上跑（回归 runner 会设 DATABASE_URL=...ragjob_qa），
    直接在开发机默认（生产）DSN 下运行会跳过，避免往真实数据写测试行。
    """
    import os
    import psycopg

    from app.config import settings

    if "ragjob_qa" not in settings.database_url and os.environ.get("ALLOW_DB_TESTS") != "1":
        print("\n（跳过数据库断言：当前不是 QA 库；需要时设 ALLOW_DB_TESTS=1）")
        return
    try:
        conn = psycopg.connect(settings.database_url, connect_timeout=3)
    except Exception as exc:  # noqa: BLE001
        print(f"\n（跳过数据库断言：{exc}）")
        return

    from app.autopilot import store as st

    try:
        st.ensure_schema(conn)
        # ---- P1-5：list_hr_actions 也要回收超时 claimed ----
        conn.execute("DELETE FROM hr_action WHERE platform = 'qa_clean'")
        conn.commit()
        conn.execute(
            "INSERT INTO hr_action (job_id, job_title, platform, kind, hr_text, reply, status, decided_at, claimed_at) "
            "VALUES (NULL, 'QA洁净度测试岗位', 'qa_clean', 'reply', '你好', '好的', 'claimed', now() - interval '31 minutes', now() - interval '31 minutes')"
        )
        conn.commit()
        rid = conn.execute("SELECT id FROM hr_action WHERE platform='qa_clean' ORDER BY id DESC LIMIT 1").fetchone()[0]
        st.list_hr_actions(conn)
        row = conn.execute("SELECT status, error FROM hr_action WHERE id=%s", (rid,)).fetchone()
        ok(row[0] == "failed", "P1-5：list_hr_actions 会把 31 分钟前的 claimed 回收成 failed", str(row))
        ok(bool(row[1]), "P1-5：回收时写入原因", str(row))

        # ---- P1-6：partial 状态 / 重发 ----
        cur = conn.execute(
            "SELECT id, status FROM greet_queue WHERE status IN ('sent','partial','failed','skipped') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
        target = cur[0] if cur else None
        snap = None
        if target is None:
            # QA 库空时造一条骨架岗位 + 队列行
            conn.execute(
                "INSERT INTO job (source, source_job_id, raw_text, detail_level) "
                "VALUES ('manual', 'qa_clean_partial', 'qa', 'digest') ON CONFLICT DO NOTHING"
            )
            jid = conn.execute(
                "SELECT id FROM job WHERE source='manual' AND source_job_id='qa_clean_partial' LIMIT 1"
            ).fetchone()
            if jid is None:
                print("\n（跳过 partial 断言：无法创建测试岗位）")
                return
            conn.execute("DELETE FROM greet_queue WHERE job_id=%s", (jid[0],))
            conn.execute(
                "INSERT INTO greet_queue (job_id, url, title, message, status, attempts) "
                "VALUES (%s, 'https://example.test/qa', 'QA测试岗', '您好，测试话术', 'claimed', 1)",
                (jid[0],),
            )
            conn.commit()
            target = conn.execute(
                "SELECT id FROM greet_queue WHERE job_id=%s ORDER BY id DESC LIMIT 1", (jid[0],)
            ).fetchone()[0]
        else:
            snap = conn.execute(
                "SELECT status, error, done_at, claimed_at, attempts FROM greet_queue WHERE id=%s", (target,)
            ).fetchone()
        res = st.report_greet(conn, target, "partial", "只发出平台默认招呼语")
        ok(res is not None and res.get("status") == "partial", "P1-6：report_greet 接受 partial", str(res))
        row = conn.execute("SELECT status, error FROM greet_queue WHERE id=%s", (target,)).fetchone()
        ok(row[0] == "partial", "P1-6：partial 落库", str(row))
        n = st.retry_partial_greets(conn, [target])
        row = conn.execute("SELECT status, error, attempts FROM greet_queue WHERE id=%s", (target,)).fetchone()
        ok(n == 1 and row[0] == "pending" and row[1] is None,
           "P1-6：retry_partial_greets 把 partial 放回 pending", f"n={n} row={row}")
        # ---- P1-7：release_greets 把未执行的 claimed 还回 pending ----
        conn.execute(
            "UPDATE greet_queue SET status='claimed', claimed_at=now(), attempts=2 WHERE id=%s", (target,)
        )
        conn.commit()
        n = st.release_greets(conn, [target])
        row = conn.execute("SELECT status, attempts, claimed_at FROM greet_queue WHERE id=%s", (target,)).fetchone()
        ok(n == 1 and row[0] == "pending" and row[2] is None,
           "P1-7：release_greets 把 claimed 还回 pending 并清 claimed_at", f"n={n} row={row}")
        ok(int(row[1]) == 1, "P1-7：还回时不增加 attempts（本次领取的 +1 被扣回）", f"attempts={row[1]}")
        # 还原被改的那行（之前有快照就还原，没有就删测试行）
        if snap is not None:
            conn.execute(
                "UPDATE greet_queue SET status=%s, error=%s, done_at=%s, claimed_at=%s, attempts=%s WHERE id=%s",
                (snap[0], snap[1], snap[2], snap[3], snap[4], target),
            )
        else:
            conn.execute("DELETE FROM greet_queue WHERE id=%s", (target,))
        conn.execute("DELETE FROM hr_action WHERE platform = 'qa_clean'")
        conn.commit()

        # ---- P0-1/P0-2/P0-3/P1-4：sync_chat_logs 端到端 ----
        import asyncio
        import time as _time

        from app.api.chat_logs import ChatLogSync, sync_chat_logs

        title = f"QA洁净度测试岗位-{int(_time.time())}"
        try:
            r = asyncio.run(sync_chat_logs(ChatLogSync(
                platform="qa_clean_sync", page_url="https://example.test/chat", job_title=title,
                messages=[
                    {"role": "HR", "text": "【面试邀请】明天下午3点方便视频面试吗？"},
                    {"role": "HR", "text": "您好，可以占用您一点时间吗？"},
                    {"role": "HR", "text": "您好，可以占用您一点时间，我想进一步了解一下这个职位[愉快]"},
                ],
            )))
            # ① 【面试邀请】不被平台提示规则误杀，且进 hr_action（interview）
            # ② HR 的「可以占用您一点时间吗？」留作 HR，不被改判成「我」
            # ③ 真正的平台默认招呼语改判成「我」
            ok(r.get("saved") == 3 and r.get("added_hr") == 2 and r.get("added_me") == 1,
               "P0-1/P0-2：sync_chat_logs 正确分流【面试邀请】/HR 礼貌问句/默认招呼语", str(r))
            jid_row = conn.execute("SELECT id FROM job WHERE source='manual' AND source_job_id=%s", (f"chat:{title}",)).fetchone()
            jid = jid_row[0] if jid_row else None
            if jid:
                roles = conn.execute(
                    "SELECT role, content FROM chat_log WHERE job_id=%s ORDER BY id", (jid,)
                ).fetchall()
                by_text = {c: ro for ro, c in roles}
                ok(by_text.get("【面试邀请】明天下午3点方便视频面试吗？") == "HR", "P0-1：面试邀请消息入库且角色 HR")
                ok(by_text.get("您好，可以占用您一点时间吗？") == "HR", "P0-2：HR 礼貌问句不被判成「我」")
                ok(by_text.get("您好，可以占用您一点时间，我想进一步了解一下这个职位[愉快]") == "我",
                   "P0-2：默认招呼语改判成「我」")
                kinds = conn.execute(
                    "SELECT kind FROM hr_action WHERE job_title=%s", (title,)
                ).fetchall()
                ok(any(k[0] == "interview" for k in kinds), "P0-1：【面试邀请】进了 hr_action", str(kinds))
            # P1-4：前 12 字相同的 HR 回复不被判成自己发的
            conn.execute(
                "INSERT INTO greet_queue (job_id, url, title, message, status, attempts) "
                "VALUES (%s, 'https://example.test/job', %s, '您好，我看到贵司在招AI工程师，方便发简历给您吗', 'sent', 1) "
                "ON CONFLICT (job_id) DO UPDATE SET message=EXCLUDED.message, status='sent'",
                (jid, title),
            )
            conn.commit()
            r2 = asyncio.run(sync_chat_logs(ChatLogSync(
                platform="qa_clean_sync", page_url="https://example.test/chat", job_title=title,
                messages=[
                    {"role": "HR", "text": "您好，我看到贵司在招AI工程师，请问还在招吗"},
                    {"role": "HR", "text": "您好，我看到贵司在招AI工程师，方便发简历给您吗"},
                ],
            )))
            ok(r2.get("added_hr") == 1 and r2.get("added_me") == 1,
               "P1-4：常见前缀的 HR 回复留作 HR、整句自己的话术改判成「我」", str(r2))
            # 2026-12-18 生产实测：UI 噪音（查看详细分析/附件简历请求已发送…）不入库也不生成 hr_action
            r_noise = asyncio.run(sync_chat_logs(ChatLogSync(
                platform="qa_clean_sync", page_url="https://example.test/chat", job_title=title,
                messages=[
                    {"role": "HR", "text": "查看详细分析"},
                    {"role": "HR", "text": "附件简历请求已发送"},
                    {"role": "HR", "text": "对方已查看了您的附件简历"},
                    {"role": "HR", "text": "有团餐，自费3.5元一顿"},
                ],
            )))
            ok(r_noise.get("added_hr") == 1 and r_noise.get("skipped_notice") == 3,
               "UI 噪音不入库、只留真实 HR 消息", str(r_noise))
            noise_actions = conn.execute(
                "SELECT hr_text FROM hr_action WHERE job_title=%s AND hr_text IN "
                "('查看详细分析','附件简历请求已发送','对方已查看了您的附件简历')", (title,)
            ).fetchall()
            ok(not noise_actions, "UI 噪音不生成 hr_action", str(noise_actions))
            # P0-3：空标题 / 区块标题不写孤儿行
            before = conn.execute("SELECT count(*) FROM chat_log WHERE job_title IS NULL AND job_id IS NULL").fetchone()[0]
            r3 = asyncio.run(sync_chat_logs(ChatLogSync(
                platform="qa_clean_sync", messages=[{"role": "HR", "text": "你好"}],
            )))
            r4 = asyncio.run(sync_chat_logs(ChatLogSync(
                platform="qa_clean_sync", job_title="职位详情", messages=[{"role": "HR", "text": "你好"}],
            )))
            r4b = asyncio.run(sync_chat_logs(ChatLogSync(
                platform="qa_clean_sync", job_title="软件工程师.pdf", messages=[{"role": "HR", "text": "你好"}],
            )))
            after = conn.execute("SELECT count(*) FROM chat_log WHERE job_title IS NULL AND job_id IS NULL").fetchone()[0]
            ok(r3.get("skipped") == "missing_title" and r4.get("skipped") == "invalid_title"
               and r4b.get("skipped") == "invalid_title",
               "P0-3：空标题/区块标题/文件名标题返回 skipped + hint",
               f"{r3.get('skipped')}/{r4.get('skipped')}/{r4b.get('skipped')}")
            ok(after == before, "P0-3：空标题/区块标题不写孤儿 chat_log", f"{before} → {after}")
        finally:
            conn.execute("DELETE FROM chat_log WHERE job_title LIKE 'QA洁净度测试岗位-%' OR job_title = '职位详情'")
            conn.execute("DELETE FROM hr_action WHERE job_title LIKE 'QA洁净度测试岗位-%'")
            conn.execute("DELETE FROM greet_queue WHERE title LIKE 'QA洁净度测试岗位-%'")
            conn.execute("DELETE FROM job WHERE source='manual' AND source_job_id LIKE 'chat:QA洁净度测试岗位-%'")
            conn.execute("DELETE FROM job WHERE source='manual' AND source_job_id = 'chat:职位详情'")
            conn.execute("DELETE FROM job WHERE source='manual' AND source_job_id = 'chat:软件工程师.pdf'")
            conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        ok(False, "数据库断言异常", f"{type(exc).__name__}: {exc}")
    finally:
        conn.close()


def main() -> int:
    part_platform_notice()
    part_platform_auto_greeting()
    part_title_filter()
    part_hr_reply_classification()
    part_our_message_exact()
    part_login_only()
    part_rules_single_source()
    part_db()
    total = passed + len(failures)
    print(f"\n{passed}/{total} 通过")
    if failures:
        for f in failures:
            print("  -", f)
    return 0 if not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
