"""把「真正发出去的 prompt」原样打出来，并测量前缀稳定性与缓存。

为什么要这个脚本
    讨论 KV-Cache 时最容易说不清的一句话是「前缀稳定」——
    必须有实物：第 1 轮和第 2 轮发出去的两段 prompt，到底哪几个字符变了。

它做三件事：
    1. 拦下 httpx 的真实请求体，逐字段 dump（system / user 原文）
    2. 对同一会话连跑两轮，做**前缀 diff**：算出 common prefix 的字符数与占比
    3. 从 llm_call 拉回 tokens_in / tokens_cached，给出服务端真实命中率

用法：
    .venv/Scripts/python.exe scripts/probe_prompt.py
    .venv/Scripts/python.exe scripts/probe_prompt.py --keep   # 保留会话不删
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

DSN = "postgresql://postgres@127.0.0.1:5433/ragjob"

CAPTURED: list[dict] = []


def _install_capture() -> None:
    """拦 httpx.AsyncClient.post，把请求体存下来（不改行为，只旁听）。"""
    import httpx

    original = httpx.AsyncClient.post

    async def patched(self, url, *args, **kwargs):
        body = kwargs.get("json")
        if body and "messages" in body:
            msgs = body["messages"]
            CAPTURED.append(
                {
                    "url": str(url),
                    "model": body.get("model"),
                    "max_tokens": body.get("max_tokens"),
                    "session_header": (kwargs.get("headers") or {}).get("x-opencode-session"),
                    "system": msgs[0]["content"] if len(msgs) > 0 else "",
                    "user": msgs[1]["content"] if len(msgs) > 1 else "",
                }
            )
        return await original(self, url, *args, **kwargs)

    httpx.AsyncClient.post = patched  # type: ignore[method-assign]


def _common_prefix(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def _est_tokens(text: str) -> int:
    """粗估 token：中文约 1 字 1 token，英文约 4 字符 1 token。

    故意不引第三方 tokenizer —— 这里只要量级，精确值以服务端 usage 为准。
    """
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    other = len(text) - cjk
    return cjk + other // 4


async def main(keep: bool) -> int:
    import psycopg

    from app.chat.agent import handle_message
    from app.db.pool import get_pool

    _install_capture()
    get_pool()

    conn = psycopg.connect(DSN)
    max_conv = conn.execute("SELECT coalesce(max(id),0) FROM conversation").fetchone()[0]

    turns = ["帮我找广州的后端岗", "那佛山呢"]
    conv_id = None
    for i, text in enumerate(turns, 1):
        before = len(CAPTURED)
        out = await handle_message(text, conv_id)
        conv_id = out.get("conversation_id") or conv_id
        print(f"\n{'='*78}\n第 {i} 轮：{text}\n  route={out.get('trace',{}).get('route')}  "
              f"jobs={len(out.get('jobs') or [])}\n{'='*78}")
        for c in CAPTURED[before:]:
            print(f"\n--- [{c['url'].split('/v1')[-1]}] model={c['model']} "
                  f"max_tokens={c['max_tokens']} session={c['session_header']} ---")
            print(f"[SYSTEM] {len(c['system'])} chars ≈ {_est_tokens(c['system'])} tok")
            print(c["system"])
            print(f"\n[USER] {len(c['user'])} chars ≈ {_est_tokens(c['user'])} tok")
            print(c["user"])

    # ---- 前缀 diff ----
    plan_calls = [c for c in CAPTURED if "规划器" in c["system"]]
    reply_calls = [c for c in CAPTURED if "对话回复" in c["system"]]
    print(f"\n\n{'#'*78}\n前缀稳定性分析\n{'#'*78}")
    for label, calls in (("意图规划", plan_calls), ("对话回复", reply_calls)):
        if len(calls) < 2:
            print(f"{label}: 只有 {len(calls)} 次调用，无法对比")
            continue
        a, b = calls[0], calls[1]
        print(f"\n{label}：")
        for field in ("system", "user"):
            x, y = a[field], b[field]
            cp = _common_prefix(x, y)
            print(f"  {field}: 第1轮 {len(x)} 字符 | 第2轮 {len(y)} 字符 | "
                  f"公共前缀 {cp} 字符（占第2轮 {100*cp/len(y) if y else 0:.1f}%）")
            if field == "user" and cp < len(y):
                tail_a = x[cp:cp+80].replace("\n", "\\n")
                tail_b = y[cp:cp+80].replace("\n", "\\n")
                print(f"    第1轮分歧处：…{tail_a}")
                print(f"    第2轮分歧处：…{tail_b}")
        # 合并后的完整 prompt 前缀（真实 cache 看的是这个）
        full_a = a["system"] + "\n" + a["user"]
        full_b = b["system"] + "\n" + b["user"]
        cp = _common_prefix(full_a, full_b)
        print(f"  合并后：公共前缀 {cp} 字符 / {len(full_b)} 字符 = "
              f"{100*cp/len(full_b) if full_b else 0:.1f}%")

    # ---- 服务端真实缓存 ----
    print(f"\n{'#'*78}\n服务端实际 tokens_cached（llm_call 表）\n{'#'*78}")
    for row in conn.execute(
        "SELECT what, tokens_in, tokens_cached FROM llm_call ORDER BY id DESC LIMIT 8"
    ):
        pct = f"{100*row[2]/row[1]:.0f}%" if row[1] else "-"
        print(f"  {row[0]:<8} in={row[1]:<5} cached={row[2]:<5} {pct}")

    if not keep:
        try:
            conv = conn.execute(
                "SELECT id FROM conversation WHERE id > %s", (max_conv,)
            ).fetchall()
            for (cid,) in conv:
                conn.execute("DELETE FROM conversation_message WHERE conversation_id=%s", (cid,))
                conn.execute("DELETE FROM conversation WHERE id=%s", (cid,))
            conn.commit()
            print(f"\n（已清理本轮新建的 {len(conv)} 个会话）")
        except Exception as exc:  # noqa: BLE001
            print(f"清理失败：{exc}")
    conn.close()
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--keep", action="store_true", help="保留会话数据")
    raise SystemExit(asyncio.run(main(ap.parse_args().keep)))
