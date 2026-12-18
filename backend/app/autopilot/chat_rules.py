"""聊天文本规则：后端与扩展共用的唯一来源。

为什么单独一个文件（2026-12-18 复核 P2-9）
    平台提示、区块标题、默认招呼语这几份词表原来在 store.py 和 extension/chat.js
    各维护一份，已经出现细微差异；改一边另一边不生效。现在以后端这份为唯一来源：
      · Python 直接 import 使用
      · 扩展通过 scripts/sync_extension_rules.py 生成 extension/rules.js
    改完这里必须重新运行同步脚本，scripts/check_cleanliness.py 会检查两者一致。

规则只认已知的平台文案，不做「任意方括号」「任意礼貌用语」这种宽泛匹配
（2026-12-18 复核 P0-1/P0-2/P0-3）。
"""

from __future__ import annotations

import re

# 平台系统通知标记（不是 HR 说的话）
PLATFORM_NOTICE_MARKERS = (
    "求职护航提示", "求职护航", "安全提示", "风险提示", "温馨提示",
    "平台提示", "系统提示", "系统通知", "官方提示", "防骗提示",
    "付费培训", "培训后包就业", "付费学习", "培训贷",
    "请勿相信", "请注意保护个人及财产安全", "举报该职位",
)

# 只有 【xxx】 里的标签本身带这些词，才当平台提示。
# 不能把所有 【...】 都当通知：【面试邀请】【简历】【急招】是 HR 正常消息。
PLATFORM_NOTICE_LABEL_WORDS = (
    "提示", "通知", "公告", "系统", "平台", "官方", "安全", "护航", "防骗", "提醒",
)

# BOSS 点「立即沟通」后平台自动替我们发出的默认招呼语模板。
# 只做规范化后的整句相等，不做子串包含 —— 「可以占用您一点时间吗？」是 HR 的
# 正常礼貌用语，不是我们发的（2026-12-18 复核 P0-2）。
PLATFORM_AUTO_GREETING_TEMPLATES = (
    "您好，可以占用您一点时间，我想进一步了解一下这个职位",
    "您好，可以占用您一点时间，我想进一步了解这个职位",
    "您好，可以占用您一点时间，我想进一步了解下这个职位",
)

# 聊天页里的“区块标题”不是岗位名。子串命中（这些词不会出现在真实岗位名里）
TITLE_BLOCKLIST = (
    "竞争者PK情况", "与职位竞争者", "猜你喜欢", "你可能喜欢", "相关推荐",
    "为你推荐", "推荐职位", "热门职位", "相似职位", "职位推荐", "看了又看",
    "竞争力分析", "分析报告", "面试题", "公司介绍", "企业介绍",
)

# 纯 UI 短语：整句相等才拒（2026-12-18 复核 P0-3 实测这些原来都通过了标题校验）
TITLE_EXACT_BLOCKLIST = (
    "职位详情", "任职要求", "沟通记录", "工作地点", "举报该职位", "聊天记录",
    "查看详细分析", "BOSS直聘", "岗位详情", "职位描述", "职位要求", "职位职责",
    "职位亮点", "职位福利", "立即沟通", "继续沟通", "查看全部", "展开", "收起",
    "公司地址", "薪资范围", "相似职位推荐", "推荐职位", "热门职位", "相关推荐",
    "为你推荐", "猜你喜欢", "你可能喜欢", "竞争力分析", "分析报告", "面试题",
    "公司介绍", "企业介绍", "你与该职位竞争者PK情况", "与职位竞争者",
    "首页", "消息", "我的", "搜索", "筛选", "更多",
)

_EMOJI_BRACKET = re.compile(r"\[[^\[\]]{1,8}\]")
_WS = re.compile(r"\s+")
_TRAIL = "。！!~～…，,"
_TRAIL_RE = re.compile(r"[，,。.!！~～…]+$")
# 文件名 / 附件名不是岗位标题（2026-12-18 生产实测：「软件工程师.pdf」被当岗位名建了骨架岗位）
_FILE_NAME_RE = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|txt|md|jpe?g|png|gif|webp|zip|rar|7z)\s*$", re.I)

# 聊天页平台 UI 文案（不是 HR 说的话）。2026-12-18 生产实测：这些被扩展当 HR 消息
# 写进 chat_log，还生成了 hr_action（查看详细分析/附件简历请求已发送…）。
UI_NOISE_TEXTS = (
    "查看详细分析", "附件简历请求已发送", "点击预览附件简历",
    "对方已同意，您的附件简历已发送给对方", "对方已查看了您的附件简历",
    "对方已查看您的附件简历", "举报该职位",
)


def norm_text(text: str) -> str:
    """去掉表情占位、空白与句尾标点，用于整句比较。"""
    t = _EMOJI_BRACKET.sub("", text or "")
    t = _WS.sub("", t)
    return _TRAIL_RE.sub("", t)


def is_platform_notice(text: str) -> bool:
    """这条“HR 消息”其实是招聘平台的系统提示。"""
    t = (text or "").strip()
    if not t:
        return False
    if any(m in t for m in PLATFORM_NOTICE_MARKERS):
        return True
    if t.startswith("【"):
        end = t.find("】")
        if 0 < end <= 16:
            label = t[1:end]
            if any(w in label for w in PLATFORM_NOTICE_LABEL_WORDS):
                return True
    # 极长的“安全提醒”文案（通常 > 150 字且不带称呼）也基本是系统插入
    if len(t) > 150 and "您好" not in t and "你好" not in t:
        if any(w in t for w in ("请注意", "财产安全", "诈骗", "警惕")):
            return True
    return False


def is_valid_chat_title(title: str | None) -> bool:
    """看起来像不像一个真实的岗位标题（而不是页面上的推荐区块/UI 标题/附件文件名）。"""
    t = (title or "").strip()
    if not t or len(t) < 2 or len(t) > 48:
        return False
    compact = _WS.sub("", t)
    if t in TITLE_EXACT_BLOCKLIST or compact in TITLE_EXACT_BLOCKLIST:
        return False
    if any(b in t for b in TITLE_BLOCKLIST):
        return False
    if all(not ch.isalnum() for ch in t):
        return False
    if t.endswith("情况") and "职位" in t:
        return False
    if _FILE_NAME_RE.search(t):
        return False
    return True


def is_ui_noise(text: str) -> bool:
    """这是聊天页的按钮/平台状态文案，不是任何人说的话。"""
    t = (text or "").strip()
    return bool(t) and t in UI_NOISE_TEXTS


def is_platform_auto_greeting(text: str) -> bool:
    """这是平台自动替我们发出的默认招呼语吗？整句规范化后相等才算。"""
    t = norm_text(text)
    if not t:
        return False
    return any(t == norm_text(tpl) for tpl in PLATFORM_AUTO_GREETING_TEMPLATES)


def extension_rules_js() -> str:
    """生成 extension/rules.js 的内容（给 scripts/sync_extension_rules.py 用）。

    生成的是判断逻辑本身，不只是词表：两边共享同一个算法，词表改一处即可。
    """
    import json

    payload = {
        "PLATFORM_NOTICE_MARKERS": list(PLATFORM_NOTICE_MARKERS),
        "PLATFORM_NOTICE_LABEL_WORDS": list(PLATFORM_NOTICE_LABEL_WORDS),
        "PLATFORM_AUTO_GREETING_TEMPLATES": list(PLATFORM_AUTO_GREETING_TEMPLATES),
        "TITLE_BLOCKLIST": list(TITLE_BLOCKLIST),
        "TITLE_EXACT_BLOCKLIST": list(TITLE_EXACT_BLOCKLIST),
        "UI_NOISE_TEXTS": list(UI_NOISE_TEXTS),
    }
    body = r"""
(function () {
  const R = __PAYLOAD__;
  const EMOJI_BRACKET = /\[[^\[\]]{1,8}\]/g;
  const WS = /\s+/g;
  const TRAIL = /[，,。.!！~～…]+$/;

  function normText(text) {
    return String(text || '').replace(EMOJI_BRACKET, '').replace(WS, '').replace(TRAIL, '');
  }

  function isPlatformNotice(text) {
    const t = String(text || '').trim();
    if (!t) return false;
    if (R.PLATFORM_NOTICE_MARKERS.some((m) => t.includes(m))) return true;
    if (t.startsWith('【')) {
      const end = t.indexOf('】');
      if (end > 0 && end <= 16) {
        const label = t.slice(1, end);
        if (R.PLATFORM_NOTICE_LABEL_WORDS.some((w) => label.includes(w))) return true;
      }
    }
    if (t.length > 150 && !t.includes('您好') && !t.includes('你好')) {
      if (['请注意', '财产安全', '诈骗', '警惕'].some((w) => t.includes(w))) return true;
    }
    return false;
  }

  function isRealJobTitle(text) {
    const t = String(text || '').trim();
    if (!t || t.length < 2 || t.length > 48) return false;
    const compact = t.replace(WS, '');
    if (R.TITLE_EXACT_BLOCKLIST.includes(t) || R.TITLE_EXACT_BLOCKLIST.includes(compact)) return false;
    if (R.TITLE_BLOCKLIST.some((b) => t.includes(b))) return false;
    if (!/[0-9A-Za-z\u4e00-\u9fff]/.test(t)) return false;
    if (t.endsWith('情况') && t.includes('职位')) return false;
    if (/\.(pdf|docx?|xlsx?|pptx?|txt|md|jpe?g|png|gif|webp|zip|rar|7z)\s*$/i.test(t)) return false;
    return true;
  }

  function isUiNoise(text) {
    return R.UI_NOISE_TEXTS.includes(String(text || '').trim());
  }

  function isPlatformAutoGreeting(text) {
    const t = normText(text);
    if (!t) return false;
    return R.PLATFORM_AUTO_GREETING_TEMPLATES.some((tpl) => normText(tpl) === t);
  }

  globalThis.__JOB_AGENT_RULES__ = {
    raw: R,
    normText,
    isPlatformNotice,
    isUiNoise,
    isRealJobTitle,
    isPlatformAutoGreeting,
  };
})();
"""
    return (
        "/* AUTO-GENERATED from backend/app/autopilot/chat_rules.py\n"
        " * by scripts/sync_extension_rules.py — 不要手改，改后端后重新运行同步脚本。 */\n"
        + body.replace("__PAYLOAD__", json.dumps(payload, ensure_ascii=False, indent=2))
    )
