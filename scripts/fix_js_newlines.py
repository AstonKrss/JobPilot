"""修掉 app.js 里被 heredoc 破坏的换行符。

问题：用 bash heredoc 写入含 `\\n` 的 Python 字符串时，shell 先把 `\\n`
解释成真实换行，导致 JS 模板字符串断裂。

这里直接把断掉的那一行修回来。用独立的 .py 文件而不是 heredoc，
避免同样的坑再踩一次。

用法：python scripts/fix_js_newlines.py
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "backend" / "static" / "app.js"

BROKEN = """    return `<div class="run-row" title="${esc(fails.map((f) => (f.source || '') + ': ' + (f.reason || '')).join('
'))}">"""

FIXED = """    const failTitle = fails
      .map((f) => (f.source || '') + ': ' + (f.reason || ''))
      .join(' / ');
    return `<div class="run-row" title="${esc(failTitle)}">`"""


def main() -> None:
    s = P.read_text(encoding="utf-8")
    if BROKEN not in s:
        print("未找到断行（可能已修）")
        return
    s = s.replace(BROKEN, FIXED, 1)
    P.write_text(s, encoding="utf-8")
    print("已修复断裂的模板字符串")


if __name__ == "__main__":
    main()
