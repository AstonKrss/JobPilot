/* AUTO-GENERATED from backend/app/autopilot/chat_rules.py
 * by scripts/sync_extension_rules.py — 不要手改，改后端后重新运行同步脚本。 */

(function () {
  const R = {
  "PLATFORM_NOTICE_MARKERS": [
    "求职护航提示",
    "求职护航",
    "安全提示",
    "风险提示",
    "温馨提示",
    "平台提示",
    "系统提示",
    "系统通知",
    "官方提示",
    "防骗提示",
    "付费培训",
    "培训后包就业",
    "付费学习",
    "培训贷",
    "请勿相信",
    "请注意保护个人及财产安全",
    "举报该职位"
  ],
  "PLATFORM_NOTICE_LABEL_WORDS": [
    "提示",
    "通知",
    "公告",
    "系统",
    "平台",
    "官方",
    "安全",
    "护航",
    "防骗",
    "提醒"
  ],
  "PLATFORM_AUTO_GREETING_TEMPLATES": [
    "您好，可以占用您一点时间，我想进一步了解一下这个职位",
    "您好，可以占用您一点时间，我想进一步了解这个职位",
    "您好，可以占用您一点时间，我想进一步了解下这个职位"
  ],
  "TITLE_BLOCKLIST": [
    "竞争者PK情况",
    "与职位竞争者",
    "猜你喜欢",
    "你可能喜欢",
    "相关推荐",
    "为你推荐",
    "推荐职位",
    "热门职位",
    "相似职位",
    "职位推荐",
    "看了又看",
    "竞争力分析",
    "分析报告",
    "面试题",
    "公司介绍",
    "企业介绍"
  ],
  "TITLE_EXACT_BLOCKLIST": [
    "职位详情",
    "任职要求",
    "沟通记录",
    "工作地点",
    "举报该职位",
    "聊天记录",
    "查看详细分析",
    "BOSS直聘",
    "岗位详情",
    "职位描述",
    "职位要求",
    "职位职责",
    "职位亮点",
    "职位福利",
    "立即沟通",
    "继续沟通",
    "查看全部",
    "展开",
    "收起",
    "公司地址",
    "薪资范围",
    "相似职位推荐",
    "推荐职位",
    "热门职位",
    "相关推荐",
    "为你推荐",
    "猜你喜欢",
    "你可能喜欢",
    "竞争力分析",
    "分析报告",
    "面试题",
    "公司介绍",
    "企业介绍",
    "你与该职位竞争者PK情况",
    "与职位竞争者",
    "首页",
    "消息",
    "我的",
    "搜索",
    "筛选",
    "更多"
  ],
  "UI_NOISE_TEXTS": [
    "查看详细分析",
    "附件简历请求已发送",
    "点击预览附件简历",
    "对方已同意，您的附件简历已发送给对方",
    "对方已查看了您的附件简历",
    "对方已查看您的附件简历",
    "举报该职位"
  ]
};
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
