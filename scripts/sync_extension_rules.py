"""把后端 chat_rules.py 的规则同步成 extension/rules.js（P2-9 单一来源）。

用法：
    .venv/Scripts/python.exe scripts/sync_extension_rules.py
    .venv/Scripts/python.exe scripts/sync_extension_rules.py --check   # 只检查是否一致
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))

from app.autopilot import chat_rules  # noqa: E402


def main() -> int:
    target = ROOT / "extension" / "rules.js"
    want = chat_rules.extension_rules_js()
    check = "--check" in sys.argv
    if check:
        have = target.read_text(encoding="utf-8") if target.exists() else ""
        if have != want:
            print("extension/rules.js 与 backend/app/autopilot/chat_rules.py 不一致；"
                  "请运行 scripts/sync_extension_rules.py")
            return 1
        print("extension/rules.js 与后端规则一致")
        return 0
    target.write_text(want, encoding="utf-8", newline="\n")
    print(f"已生成 {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
