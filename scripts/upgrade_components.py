"""升级组件层：按钮、表单、列表项、徽章、空状态。

与 upgrade_css.py 分开，因为这部分是**逐段替换**（每段有明确边界），
整体重写容易漏掉后加的组件规则（简历展开、匹配结果、定制结果等）。

用法：python scripts/upgrade_components.py
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "backend" / "static" / "style.css"

# 每项：(起始标记, 结束标记, 新内容)
# 结束标记为 None 表示替换到文件末尾前的下一个 section 标记
PATCHES = [
    # ---------- 按钮 ----------
    (
        "button {\n",
        "/* ---------- 平台分类 ---------- */",
        r'''button {
  font-family: inherit;
  font-size: 13px;
  padding: 8px 17px;
  border-radius: 999px;
  border: 1px solid transparent;
  background: rgba(120, 120, 128, .10);
  color: var(--text-2);
  font-weight: 540;
  cursor: pointer;
  /* 位移用 transform，颜色用 background；两者分开写时长：
     transform 要跟手（快），颜色可以稍慢一点显得柔和 */
  transition: background var(--t-fast) var(--ease),
              color var(--t-fast) var(--ease),
              box-shadow var(--t-fast) var(--ease),
              transform 90ms var(--ease);
}
button:hover:not(:disabled) {
  background: rgba(120, 120, 128, .16);
  color: var(--text);
  box-shadow: var(--shadow-xs);
}
/* 按下回弹：0.97 太小看不出来，0.955 才有"按下去"的手感 */
button:active:not(:disabled) { transform: scale(.955); }
button:disabled { opacity: .42; cursor: not-allowed; }

button:focus-visible, .tab:focus-visible, .check:focus-within {
  outline: 2.5px solid rgba(79, 70, 229, .45);
  outline-offset: 2px;
}

/* 主按钮：渐变 + 投影。纯色填充在紫灰背景上会"陷进去"，
   加一点同色系投影才能让它浮起来（这是 iOS 扁平风缺少的一层） */
button.primary {
  background: var(--primary-grad);
  color: #fff;
  font-weight: 620;
  box-shadow: 0 1px 2px rgba(79, 70, 229, .20), 0 4px 12px -2px rgba(79, 70, 229, .38);
}
button.primary:hover:not(:disabled) {
  /* 悬停时提亮而不是变暗：变暗是"禁用"的语感 */
  filter: brightness(1.07) saturate(1.05);
  box-shadow: 0 2px 4px rgba(79, 70, 229, .22), 0 8px 20px -4px rgba(79, 70, 229, .50);
  transform: translateY(-1px);
  color: #fff;
}
button.primary:active:not(:disabled) {
  transform: translateY(0) scale(.975);
  box-shadow: 0 1px 2px rgba(79, 70, 229, .24);
}

button.small { padding: 5px 13px; font-size: 12px; }
button.danger { color: var(--danger); }
button.danger:hover:not(:disabled) { background: var(--danger-weak); color: #c3272c; }

/* 图标按钮（仅图标，正方形）：工具栏、关闭、折叠用 */
button.icon-btn {
  padding: 0;
  width: 30px; height: 30px;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  border-radius: 9px;
  color: var(--muted);
}
button.icon-btn:hover:not(:disabled) { color: var(--text); background: rgba(120, 120, 128, .14); }
button.icon-btn svg { width: 16px; height: 16px; }

''',
    ),
    # ---------- 表单 ----------
    (
        'select, input[type="text"], input[type="file"], textarea {\n',
        "/* 文件输入：把原生按钮整形成与主按钮协调的样子 */",
        r'''select, input[type="text"], input[type="file"], textarea {
  font-family: inherit;
  font-size: 13px;
  color: var(--text);
  background: #fff;
  /* 输入框边框必须比卡片描边重一档，否则会"融进"卡片里看不出可输入 */
  border: 1px solid rgba(60, 60, 67, .16);
  border-radius: var(--radius-s);
  padding: 9px 12px;
  transition: border-color var(--t-fast) var(--ease),
              box-shadow var(--t-fast) var(--ease),
              background var(--t-fast) var(--ease);
}
select:hover, input[type="text"]:hover, textarea:hover {
  border-color: rgba(60, 60, 67, .26);
  background: #fefeff;
}
select:focus, input:focus, textarea:focus {
  outline: none;
  border-color: var(--primary);
  background: #fff;
  /* 焦点环用主色 18% —— 太淡看不出焦点，太浓像报错 */
  box-shadow: 0 0 0 3.5px rgba(79, 70, 229, .16);
}

textarea { width: 100%; resize: vertical; line-height: 1.7; }
select { min-width: 168px; cursor: pointer; }

/* 下拉箭头自绘：原生 select 的箭头各浏览器不一致，且和整体风格不搭 */
select {
  appearance: none;
  -webkit-appearance: none;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5 6 6.5 11 1.5' stroke='%236b6878' stroke-width='1.6' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 11px center;
  padding-right: 30px;
}

''',
    ),
    # ---------- 列表 ----------
    (
        ".list { display: flex; flex-direction: column; gap: 9px; }\n",
        "/* ---------- 简历展开 ---------- */",
        r'''.list { display: flex; flex-direction: column; gap: 8px; }

/* 列表项：从"融入卡片的透明行"改成"独立的小卡片"。
   原来是 background: transparent + hover 时才上色 —— 结果是整片列表
   看起来像一坨文本，行与行之间只有 13px 内边距在撑。
   改成有小边框 + 极浅阴影后，每行是独立对象，扫读时边界清楚得多 */
.item {
  border: 1px solid rgba(60, 60, 67, .06);
  border-radius: var(--radius-s);
  padding: 13px 15px;
  background: var(--card);
  box-shadow: var(--shadow-xs);
  transition: background var(--t-fast) var(--ease),
              border-color var(--t-fast) var(--ease),
              box-shadow var(--t-mid) var(--ease),
              transform var(--t-mid) var(--ease);
}
.item:hover {
  background: #fdfcff;
  border-color: rgba(79, 70, 229, .16);
  box-shadow: var(--shadow-s);
  transform: translateY(-1px);
}

.item-row { display: flex; gap: 12px; align-items: flex-start; }

.item-main { flex: 1; min-width: 0; }

.item-title {
  font-weight: 570;
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
  margin-bottom: 4px;
  font-size: 13.5px;
}

.item-meta { color: var(--muted); font-size: 12.5px; }
.item-actions { display: flex; gap: 6px; flex-shrink: 0; align-items: center; }

.badge {
  display: inline-block;
  font-size: 11px;
  padding: 2px 9px;
  border-radius: 999px;
  background: rgba(120, 120, 128, .11);
  color: var(--muted);
  font-weight: 540;
  white-space: nowrap;
  letter-spacing: .005em;
}
.badge.ok { background: var(--ok-weak); color: var(--ok); }
.badge.warn { background: var(--warn-weak); color: var(--warn); }
.badge.bad { background: var(--danger-weak); color: var(--danger); }
.badge.info { background: var(--primary-weak); color: var(--primary-dark); }

/* 空状态：加一个虚线框内的图标占位，而不是只有一行灰字 */
.empty {
  color: var(--faint);
  font-size: 13px;
  padding: 34px 14px;
  text-align: center;
  border: 1.5px dashed var(--line-strong);
  border-radius: var(--radius-s);
  background: linear-gradient(180deg, #fbfbfe, #f7f7fc);
  line-height: 1.75;
}

/* 骨架屏：数据在路上的时候给形状，比"加载中…"的一行字更有反馈感 */
@keyframes shimmer {
  from { background-position: -320px 0; }
  to   { background-position: 320px 0; }
}
.skeleton {
  border-radius: var(--radius-xs);
  background: linear-gradient(90deg, #eeeef4 25%, #f6f6fb 50%, #eeeef4 75%);
  background-size: 640px 100%;
  animation: shimmer 1.35s linear infinite;
}
.skeleton-row { height: 54px; margin-bottom: 8px; }

''',
    ),
]


def main() -> None:
    s = P.read_text(encoding="utf-8")
    changed = 0
    for start_marker, end_marker, new in PATCHES:
        if start_marker not in s:
            print(f"!! 找不到起点：{start_marker[:50]!r}")
            continue
        i = s.index(start_marker)
        j = s.index(end_marker, i) if end_marker else len(s)
        s = s[:i] + new + s[j:]
        changed += 1
        print(f"✓ 替换 {start_marker[:40]!r}")
    P.write_text(s, encoding="utf-8")
    print(f"\n完成 {changed}/{len(PATCHES)} 段，共 {len(s)} 字符")


if __name__ == "__main__":
    main()
