"""升级对话页样式：气泡、输入区、消息头。

对话页是最复杂的视图（消息流 + 固定输入 + 卡片），单独一段脚本，
因为它的规则分散在 6 个地方，逐条 Edit 容易漏。

用法：python scripts/upgrade_chat.py
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
P = ROOT / "backend" / "static" / "style.css"

PATCHES = [
    # ---------- 用户气泡 ----------
    (
        """/* 用户消息：右侧浅底气泡 */
.msg-user { display: flex; justify-content: flex-end; }
.msg-user .bubble {
  max-width: 78%;
  background: #eceff5;
  color: var(--text);
  padding: 10px 15px;
  border-radius: 16px 16px 4px 16px;
  font-size: 14px;
  line-height: 1.7;
  word-break: break-word;
}""",
        """/* 用户消息：右侧主色气泡。
   原来用 #eceff5 中性灰 —— 在紫灰背景上几乎和背景同色，用户消息"看不见"。
   改成主色渐变后有两个效果：一是从背景里跳出来，
   二是让"谁是提问者"一眼可辨（助手消息是纯文本，不套气泡） */
.msg-user { display: flex; justify-content: flex-end; }
.msg-user .bubble {
  max-width: 78%;
  background: var(--primary-grad);
  color: #fff;
  padding: 11px 16px;
  border-radius: 17px 17px 5px 17px;
  font-size: 14px;
  line-height: 1.7;
  word-break: break-word;
  box-shadow: 0 2px 6px -1px rgba(79, 70, 229, .28),
              0 6px 16px -6px rgba(79, 70, 229, .34);
  animation: bubble-in 260ms var(--ease-out);
}
@keyframes bubble-in {
  from { opacity: 0; transform: translateY(6px) scale(.97); }
  to   { opacity: 1; transform: none; }
}""",
    ),
    # ---------- 输入区 ----------
    (
        """.composer-box {
  max-width: 860px;
  margin: 0 auto;
  display: flex;
  align-items: flex-end;
  gap: 8px;
  background: var(--card);
  border: 1px solid var(--line-strong);
  border-radius: 18px;
  padding: 8px 8px 8px 14px;
  box-shadow: var(--shadow);
  transition: border-color .13s, box-shadow .13s;
}
.composer-box:focus-within {
  border-color: rgba(0, 122, 255, .55);
  box-shadow: 0 0 0 3px rgba(0, 122, 255, .1), var(--shadow);
}""",
        """/* 输入框：整页最重要的交互元素，要"浮"起来。
   圆角从 18px 提到 24px（胶囊感），聚焦时叠一圈主色柔光环 */
.composer-box {
  max-width: 860px;
  margin: 0 auto;
  display: flex;
  align-items: flex-end;
  gap: 8px;
  background: var(--card);
  border: 1px solid rgba(60, 60, 67, .10);
  border-radius: 24px;
  padding: 8px 8px 8px 16px;
  box-shadow: var(--shadow);
  transition: border-color var(--t-fast) var(--ease),
              box-shadow var(--t-mid) var(--ease),
              transform var(--t-mid) var(--ease);
}
.composer-box:focus-within {
  border-color: rgba(79, 70, 229, .42);
  box-shadow: 0 0 0 4px rgba(79, 70, 229, .10), var(--shadow-hover);
  transform: translateY(-1px);
}""",
    ),
    # ---------- 发送按钮 ----------
    (
        """.send-btn {
  flex: none;
  width: 34px; height: 34px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: var(--primary-grad);
  color: #fff;
  font-size: 16px;
  line-height: 1;
  display: grid;
  place-items: center;
  box-shadow: 0 6px 14px -8px rgba(0, 122, 255, .8);
}
.send-btn:hover:not(:disabled) { filter: brightness(1.08); background: var(--primary-grad); }
.send-btn:disabled { background: #d8dae0; box-shadow: none; opacity: 1; color: #fff; }""",
        """.send-btn {
  flex: none;
  width: 36px; height: 36px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: var(--primary-grad);
  color: #fff;
  font-size: 16px;
  line-height: 1;
  display: grid;
  place-items: center;
  box-shadow: 0 2px 4px rgba(79, 70, 229, .26),
              0 6px 16px -6px rgba(79, 70, 229, .62);
  transition: transform var(--t-fast) var(--ease),
              box-shadow var(--t-fast) var(--ease),
              filter var(--t-fast) var(--ease);
}
.send-btn:hover:not(:disabled) {
  filter: brightness(1.08);
  transform: translateY(-1px) scale(1.04);
  box-shadow: 0 3px 6px rgba(79, 70, 229, .30),
              0 10px 22px -8px rgba(79, 70, 229, .72);
}
.send-btn:active:not(:disabled) { transform: scale(.93); }
.send-btn:disabled {
  background: #dcdbe4;
  box-shadow: none;
  opacity: 1;
  color: #fff;
}""",
    ),
]


def main() -> None:
    s = P.read_text(encoding="utf-8")
    n = 0
    for old, new in PATCHES:
        if old not in s:
            print(f"!! 未找到片段：{old[:60]!r}")
            continue
        s = s.replace(old, new, 1)
        n += 1
    P.write_text(s, encoding="utf-8")
    print(f"完成 {n}/{len(PATCHES)} 段")


if __name__ == "__main__":
    main()
