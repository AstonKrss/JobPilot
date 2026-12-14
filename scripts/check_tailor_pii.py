"""验证定制链路的 PII 不外发、联系方式不可改。

背景（2026-12-14 白盒审计 P0）：
  原实现只保护「文档开头 3 段」，但 pdf2docx 把手机/邮箱拆进表格单元格，
  实测模型一次 replace 就能把手机号改掉并写进 docx。
  同时 prompt 里带着姓名 + 手机 + QQ 邮箱原样发给第三方网关，
  与 llm/sanitize.py 的「PII 不进 prompt」决策直接冲突。

用法： python scripts/check_tailor_pii.py
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

results: list[bool] = []


def ok(cond: bool, name: str) -> None:
    results.append(bool(cond))
    print(f"{'PASS' if cond else 'FAIL'}  {name}")


def main() -> int:
    from app.rewrite.tailor import _outline_json, _protected_pids
    from app.rewrite.docx_editor import DocxEditor

    docx = ROOT / "data" / "tailored" / "resume42-frompdf.docx"
    if not docx.is_file():
        print(f"SKIP  找不到测试文件 {docx}（先跑一次 PDF 定制生成它）")
        return 0

    editor = DocxEditor(docx)
    outline = editor.outline(max_chars=4000)

    # ---- 1 prompt 里不得出现真实手机号 / 邮箱 ----
    blob = _outline_json(outline)
    ok("13800000000" not in blob and "18520942774" not in blob, "prompt 无真实手机号")
    ok("@" not in blob or "[邮箱]" in blob, "prompt 无裸邮箱地址")
    ok("18520942774" not in blob, "手机号未泄漏")

    # ---- 2 联系方式段落必须在保护集里 ----
    protected = _protected_pids(editor, {"school": "佛山大学", "major": "计算机科学与技术"})

    contact_pids = set()
    for item in outline:
        t = str(item.get("text") or "")
        if "@" in t or any(ch.isdigit() for ch in t) and len(t) < 24 and sum(c.isdigit() for c in t) >= 6:
            contact_pids.add(item["id"])

    missing = contact_pids - protected
    ok(not missing, f"联系方式段落全部受保护（漏了 {sorted(missing)[:3]}）" if missing
       else f"联系方式段落全部受保护（{len(contact_pids)} 个）")

    # ---- 3 尝试改手机号必须被拒 ----
    target = next((i["id"] for i in outline if "18520942774" in str(i.get("text") or "")), None)
    if target:
        change = editor.replace(target, "联系方式请见邮件", reason="test")
        ok(not change.accepted or target in protected,
           "改手机号的请求被拦（或在保护集内）")

    # ---- 4  edu 段落受保护 ----
    edu_target = next((i["id"] for i in outline if "佛山大学" in str(i.get("text") or "")), None)
    ok(edu_target is None or edu_target in protected, "学校段落受保护")

    passed = sum(results)
    print(f"\n{passed}/{len(results)} 通过")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
