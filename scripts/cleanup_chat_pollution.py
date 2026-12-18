"""聊天记录污染清理的可复现脚本（P2-11）。

背景
    2026-12-16/17 生产库清理只留下了一份手工备份 JSON，仓库里没有可审计的清理
    规则；2026-12-18 复核要求清理可复现，并把孤儿记录归类。

规则（幂等，可反复跑；默认 dry-run，加 --apply 才写库）
    1. 孤儿 chat_log（job_id 为空或 job_title 为空）：
       · 内容规范化后能匹配到已发 greet_queue.message → 重新映射到那个岗位
         （用 job_profile 的 title 回填 job_title）
       · 匹配不到且是平台提示/UI 噪音/默认招呼语 → 删除（不是 HR 对话）
       · 其余真实对话 → 归到合成岗位「未关联会话（历史同步）」
    2. 污染标题的 chat_log（is_valid_chat_title 为假，如「软件工程师.pdf」/区块标题）：
       · 能按 greet_queue.message 匹配回真实岗位就回填
       · 平台提示/UI 噪音 → 删除
       · 其余真实对话 → 归到合成岗位（不丢真实 HR 对话）
    3. hr_action 的 job_title/job_id 为空或标题不合法：
       · 平台提示/UI 噪音（查看详细分析/附件简历请求已发送…）→ 删除
       · 其余 → 归到合成岗位
    4. 清理不再被任何 chat_log 引用的 chat:xxx 骨架岗位
    4. 历史 partial 校正：greet_queue 状态 sent 但
       · error 明确写着「已发平台默认招呼语，追加话术失败」→ partial
       · 或 chat_log 里只有平台默认招呼语、没有自定义话术 → partial
    5. 清掉模型网关失败时的假失败结论：
       job_decision verdict='failed' AND reason='模型这一批没返回结果'
    6. 历史备份脱敏：把 --redact-backup 指向的 JSON 写成脱敏版
       （content/hr_text 换成 sha256 + 长度 + 前 6 字），原始文件建议移到
       gitignore 的 _private/ 里。

用法（在项目根目录）
    .venv/Scripts/python.exe scripts/cleanup_chat_pollution.py              # dry-run
    .venv/Scripts/python.exe scripts/cleanup_chat_pollution.py --apply
    .venv/Scripts/python.exe scripts/cleanup_chat_pollution.py --redact-backup qa-audit-20261216/evidence/cleanup_backup_20261217.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

UNLINKED_TITLE = "未关联会话（历史同步）"
UNLINKED_KEY = "chat:__unlinked__"
# 这些短句是页面按钮/平台 UI，不是对话内容
UI_NOISE = {
    "查看详细分析", "举报该职位", "同意", "确定", "取消", "关闭", "发送",
    "发送简历", "发简历", "换微信", "查看详情", "继续沟通", "立即沟通",
    "附件简历请求已发送", "点击预览附件简历", "已读", "未读", "送达", "展开", "收起",
}


def _norm(s: str) -> str:
    from app.autopilot import chat_rules

    return chat_rules.norm_text(s)


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", errors="replace")).hexdigest()[:16]


def redact_backup(path: Path) -> int:
    """把备份 JSON 里的聊天原文替换成哈希 + 长度 + 前 6 字。返回脱敏条数。"""
    data = json.loads(path.read_text(encoding="utf-8"))
    n = 0
    for key in ("chat_log_job224", "hr_action"):
        for row in data.get(key) or []:
            for field in ("content", "hr_text", "reply"):
                if field in row and isinstance(row[field], str) and row[field]:
                    txt = row[field]
                    row[field] = {
                        "redacted": True,
                        "sha256_16": _sha(txt),
                        "len": len(txt),
                        "head": txt[:6] + ("…" if len(txt) > 6 else ""),
                    }
                    n += 1
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8", newline="\n")
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认只打印计划）")
    ap.add_argument("--backup", default="", help="写库前的备份路径（默认 data/cleanup_backup_<ts>.json，已 gitignore）")
    ap.add_argument("--redact-backup", default="", help="只做一件事：把指定备份 JSON 脱敏")
    args = ap.parse_args()

    if args.redact_backup:
        n = redact_backup(ROOT / args.redact_backup)
        print(f"已脱敏 {n} 个文本字段：{args.redact_backup}")
        return 0

    import psycopg

    from app.autopilot import chat_rules, store as st
    from app.config import settings

    conn = psycopg.connect(settings.database_url)
    st.ensure_schema(conn)
    plan = {"remap": [], "delete": [], "unlink": [], "partial": [], "bad_decision": 0}
    try:
        rows = conn.execute(
            "SELECT id, job_title, job_id, role, content FROM chat_log "
            "WHERE job_title IS NULL OR TRIM(job_title) = '' OR job_id IS NULL ORDER BY id"
        ).fetchall()
        greets = conn.execute(
            "SELECT g.job_id, COALESCE(p.title, g.title), g.message FROM greet_queue g "
            "LEFT JOIN job_profile p ON p.job_id = g.job_id AND p.is_current "
            "WHERE g.message IS NOT NULL"
        ).fetchall()
        by_norm: dict[str, tuple[int, str]] = {}
        for jid, ptitle, msg in greets:
            if msg:
                by_norm.setdefault(_norm(msg), (int(jid), ptitle or ""))
        for cid, jt, jid, role, content in rows:
            t = (content or "").strip()
            hit = by_norm.get(_norm(t))
            if hit:
                plan["remap"].append((cid, jt, jid, hit[0], hit[1], t[:40]))
            elif (st.is_platform_notice(t) or st.is_platform_auto_greeting(t)
                  or chat_rules.is_ui_noise(t)):
                plan["delete"].append((cid, jt, role, t[:40]))
            else:
                plan["unlink"].append((cid, jt, jid, role, t[:40]))
        # 污染标题
        title_rows = conn.execute(
            "SELECT id, job_title, job_id, content FROM chat_log "
            "WHERE job_title IS NOT NULL AND TRIM(job_title) <> ''"
        ).fetchall()
        for cid, jt, jid, content in title_rows:
            if st.is_valid_chat_title(jt):
                continue
            hit = by_norm.get(_norm(content or ""))
            t = (content or "").strip()
            if hit:
                plan["remap"].append((cid, jt, jid, hit[0], hit[1], t[:40]))
            elif (st.is_platform_notice(t) or st.is_platform_auto_greeting(t)
                  or chat_rules.is_ui_noise(t)):
                plan["delete"].append((cid, jt, "?", t[:40]))
            else:
                plan["unlink"].append((cid, jt, jid, "?", t[:40]))
        # 历史 partial
        for gid, jid, err, msg in conn.execute(
            "SELECT id, job_id, error, message FROM greet_queue WHERE status='sent'"
        ).fetchall():
            if err and "已发平台默认招呼语" in err:
                plan["partial"].append((gid, jid, "error 写明追加话术失败"))
                continue
            my_rows = conn.execute(
                "SELECT content FROM chat_log WHERE job_id=%s AND role='我'", (jid,)
            ).fetchall()
            if not my_rows:
                continue
            has_custom = any(_norm(c[0] or "") == _norm(msg or "") for c in my_rows)
            if not has_custom and all(st.is_platform_auto_greeting(c[0] or "") for c in my_rows):
                plan["partial"].append((gid, jid, "chat_log 只有平台默认招呼语"))
        plan["bad_decision"] = int(conn.execute(
            "SELECT count(*) FROM job_decision WHERE verdict='failed' AND reason='模型这一批没返回结果'"
        ).fetchone()[0])
        hr_bad = conn.execute(
            "SELECT id, job_title, hr_text FROM hr_action WHERE job_title IS NULL OR TRIM(job_title)=''"
        ).fetchall()
        # 标题不合法的 hr_action：UI 噪音直接删；真实 HR 话术放到未关联会话
        hr_noise = []
        hr_move = []
        for hid, hjt, htext in conn.execute("SELECT id, job_title, hr_text FROM hr_action").fetchall():
            if hjt and st.is_valid_chat_title(hjt):
                continue
            t = (htext or "").strip()
            if st.is_platform_notice(t) or st.is_platform_auto_greeting(t) or chat_rules.is_ui_noise(t):
                hr_noise.append((hid, hjt, t[:30]))
            elif hjt and str(hjt).strip():
                hr_move.append((hid, hjt, t[:30]))
        noise_ids = {x[0] for x in hr_noise}
        hr_bad = [x for x in hr_bad if x[0] not in noise_ids]
        hr_bad_ids = {x[0] for x in hr_bad} | {x[0] for x in hr_move}

        print(f"== 清理计划（{'APPLY' if args.apply else 'DRY-RUN'}）==")
        print(f"重新映射 chat_log：{len(plan['remap'])} 条")
        for x in plan["remap"]:
            print("  remap", x)
        print(f"删除（平台提示/UI噪音/污染且无法匹配）：{len(plan['delete'])} 条")
        for x in plan["delete"]:
            print("  del  ", x)
        print(f"归到「{UNLINKED_TITLE}」：{len(plan['unlink'])} 条 + hr_action {len(hr_bad_ids)} 条")
        for x in plan["unlink"]:
            print("  link ", x)
        for x in hr_move:
            print("  hrlink", x)
        if hr_noise:
            print(f"删除 UI 噪音 hr_action：{len(hr_noise)} 条")
            for x in hr_noise:
                print("  hrdel ", x)
        print(f"历史 sent → partial 校正：{len(plan['partial'])} 条")
        for x in plan["partial"]:
            print("  part ", x)
        print(f"清除模型失败假结论 job_decision：{plan['bad_decision']} 条")

        if not args.apply:
            print("\n（dry-run，未写库。加 --apply 执行）")
            return 0

        backup = Path(args.backup) if args.backup else ROOT / "data" / f"cleanup_backup_{time.strftime('%Y%m%d_%H%M%S')}.json"
        backup.parent.mkdir(parents=True, exist_ok=True)
        snap = {}
        snap["chat_log"] = [list(r) for r in conn.execute(
            "SELECT id, platform, page_url, job_title, job_id, role, content, synced_at::text "
            "FROM chat_log WHERE id = ANY(%s)",
            ([x[0] for x in plan["remap"] + plan["delete"] + plan["unlink"]],),
        ).fetchall()] if (plan["remap"] or plan["delete"] or plan["unlink"]) else []
        snap["hr_action"] = [list(r) for r in conn.execute(
            "SELECT id, job_id, job_title, kind, status, error, hr_text FROM hr_action WHERE id = ANY(%s)",
            (list(hr_bad_ids) + [x[0] for x in hr_noise],),
        ).fetchall()] if (hr_bad_ids or hr_noise) else []
        backup.write_text(json.dumps(snap, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        print(f"备份已写到 {backup}（data/ 已 gitignore）")

        # 合成岗位
        row = conn.execute("SELECT id FROM job WHERE source='manual' AND source_job_id=%s", (UNLINKED_KEY,)).fetchone()
        if row is None:
            row = conn.execute(
                "INSERT INTO job (source, source_job_id, raw_text, detail_level) "
                "VALUES ('manual', %s, %s, 'digest') RETURNING id",
                (UNLINKED_KEY, UNLINKED_TITLE),
            ).fetchone()
        unlinked_id = int(row[0])

        for cid, old_t, old_jid, new_jid, new_title, _ in plan["remap"]:
            # 同名同角色同内容冲突时直接删掉这条（另一条已存在）
            dup = conn.execute(
                "SELECT id FROM chat_log WHERE platform=(SELECT platform FROM chat_log WHERE id=%s) "
                "AND coalesce(job_title,'')=%s AND role=(SELECT role FROM chat_log WHERE id=%s) "
                "AND content=(SELECT content FROM chat_log WHERE id=%s) AND id<>%s LIMIT 1",
                (cid, new_title or "", cid, cid, cid),
            ).fetchone()
            if dup:
                conn.execute("DELETE FROM chat_log WHERE id=%s", (cid,))
            else:
                conn.execute("UPDATE chat_log SET job_id=%s, job_title=%s WHERE id=%s", (new_jid, new_title, cid))
        for cid, *_ in plan["delete"]:
            conn.execute("DELETE FROM chat_log WHERE id=%s", (cid,))
        for cid, *_ in plan["unlink"]:
            conn.execute("UPDATE chat_log SET job_id=%s, job_title=%s WHERE id=%s", (unlinked_id, UNLINKED_TITLE, cid))
        for hid, *_ in hr_bad:
            conn.execute("UPDATE hr_action SET job_id=%s, job_title=%s WHERE id=%s", (unlinked_id, UNLINKED_TITLE, hid))
        for hid, *_ in hr_move:
            conn.execute("UPDATE hr_action SET job_id=%s, job_title=%s WHERE id=%s", (unlinked_id, UNLINKED_TITLE, hid))
        for hid, *_ in hr_noise:
            conn.execute("DELETE FROM hr_action WHERE id=%s", (hid,))
        # 清理不再被任何 chat_log 引用的「chat:xxx」骨架岗位（如文件名被当标题建的）
        conn.execute(
            "DELETE FROM job j WHERE j.source='manual' AND j.source_job_id LIKE 'chat:%%' "
            "AND j.source_job_id <> %s AND NOT EXISTS (SELECT 1 FROM chat_log c WHERE c.job_id = j.id)",
            (UNLINKED_KEY,),
        )
        for gid, *_ in plan["partial"]:
            conn.execute(
                "UPDATE greet_queue SET status='partial', "
                "error=COALESCE(NULLIF(error,''), '只发出平台默认招呼语，自定义话术未发出（历史校正）') WHERE id=%s",
                (gid,),
            )
        conn.execute("DELETE FROM job_decision WHERE verdict='failed' AND reason='模型这一批没返回结果'")
        conn.commit()
        print("已应用。")
        return 0
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
