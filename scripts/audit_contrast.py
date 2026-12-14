"""对比度审计：校验所有文本色令牌是否符合 WCAG AA。

为什么需要单独一个脚本
    改配色时最容易出的问题不是"变丑"，而是"变得看不清"——
    而对比度下降是渐进的：从 #a0a0ad 调到 #6e6e7f 看着都还行，
    但前者在白底上只有 2.58:1（不达标），后者 5.00:1（达标）。
    肉眼判断不了这种差别，必须算。

标准
    WCAG AA 正文要求 4.5:1
    大字（≥18px 或 ≥14px 粗体）可放宽到 3:1
    本项目所有文本类元素都按正文标准要求（最浅一级是 12.5px 提示文字）

它检查什么
    1. 从 base.css 里解析出 :root 与深色模式下的文本/背景令牌
    2. 按"文本色 × 背景色"的每一种组合算对比度
    3. 报告不达标的组合

用法：
    .venv/Scripts/python.exe scripts/audit_contrast.py
    .venv/Scripts/python.exe scripts/audit_contrast.py -v   # 打印全部组合
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE_CSS = ROOT / "backend" / "static" / "css" / "base.css"

AA_NORMAL = 4.5
AA_LARGE = 3.0


def _lum(hex_color: str) -> float:
    h = hex_color.lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i : i + 2], 16) / 255 for i in (0, 2, 4))

    def f(c: float) -> float:
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def contrast(fg: str, bg: str) -> float:
    l1, l2 = _lum(fg), _lum(bg)
    hi, lo = max(l1, l2), min(l1, l2)
    return (hi + 0.05) / (lo + 0.05)


def parse_tokens(css: str, *, dark: bool = False) -> dict[str, str]:
    """从 CSS 里抓出 --text-* 与 --surface-* / --card 等颜色令牌。"""
    # 深色模式块单独切出来
    if dark:
        m = re.search(r"@media \(prefers-color-scheme: dark\) \{(.*?)\n\}", css, re.S)
        if not m:
            return {}
        block = m.group(1)
    else:
        m = re.search(r":root \{(.*?)\n\}", css, re.S)
        block = m.group(1) if m else css

    out: dict[str, str] = {}
    for name, value in re.findall(r"--([a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{3,8})", block):
        out[name] = value
    return out


def main() -> int:
    if not BASE_CSS.exists():
        print(f"找不到 {BASE_CSS}")
        return 1

    css = BASE_CSS.read_text(encoding="utf-8")
    verbose = "-v" in sys.argv

    fails: list[str] = []
    total = 0

    for mode, dark in (("浅色", False), ("深色", True)):
        tokens = parse_tokens(css, dark=dark)
        if not tokens:
            print(f"\n[{mode}] 未解析到令牌")
            continue

        # 文本色：text-1..4 + 状态色
        text_keys = [k for k in tokens if k.startswith("text-")]
        status_keys = [k for k in ("ok", "warn", "danger", "info", "accent") if k in tokens]
        # 背景：所有 surface-*，**排除 surface-inverse**。
        # 它是深色块（对话里的用户气泡、toast），上面永远用白字，
        # 拿 text-* 去配它只会产生一堆无意义的失败。
        bg_keys = [
            k for k in tokens
            if k.startswith("surface-") and k != "surface-inverse"
        ]

        print(f"\n[{mode}模式] 文本 {len(text_keys)} 个 × 背景 {len(bg_keys)} 个")

        for tk in sorted(text_keys) + status_keys:
            fg = tokens[tk]
            for bk in sorted(bg_keys):
                bg = tokens[bk]
                ratio = contrast(fg, bg)
                total += 1
                ok = ratio >= AA_NORMAL
                if verbose:
                    mark = "✅" if ok else "❌"
                    print(f"  {mark} {tk:<10} on {bk:<12} {ratio:5.2f}:1")
                if not ok:
                    # surface-2/3 是"页面底"，提示文字通常不铺在那里；
                    # 但依然记录，让调用方判断
                    fails.append(f"[{mode}] {tk} on {bk} = {ratio:.2f}:1")

    print(f"\n{'='*60}")
    if fails:
        print(f"❌ {len(fails)}/{total} 个组合未达 AA（4.5:1）：\n")
        for f in fails:
            print("  " + f)
        print("\n说明：如果失败的是 text-3/4 在 surface-2/3 上，")
        print("      先确认这些文字是否真的会出现在那个背景上。")
        return 1

    print(f"✅ {total} 个组合全部达到 WCAG AA（4.5:1）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
