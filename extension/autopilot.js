/* 小新求职 · Autopilot 执行端（BOSS 直聘）
 *
 * 只做后端交给它的三件事，不做任何决策：
 *   1. scrape-detail-now   在详情页抓完整 JD（补全"仅摘要"的岗位）
 *   2. greet-now           在详情页点「立即沟通」，在会话里填入话术并发送
 *   3. read-greet-state    判断这个岗位是否已经沟通过（按钮变成「继续沟通」）
 *
 * 为什么是独立文件：content.js 是用户手动操作的面板（58KB），
 * 把自动化塞进去会让"用户点按钮"和"后台自动跑"两条路径互相干扰。
 *
 * 边界
 *   · 只在 BOSS 生效；只在用户自己已登录的浏览器里运行
 *   · 每个动作之间留随机间隔，单轮条数由后端额度控制
 *   · 发现登录墙 / 验证码 / 额度用完的提示，立即停止并回报，不硬闯
 */
(() => {
  if (globalThis.__jobAgentAutopilotReady) return;
  globalThis.__jobAgentAutopilotReady = true;
  if (!location.hostname.endsWith('zhipin.com')) return;

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const rand = (a, b) => a + Math.random() * (b - a);

  function visible(el) {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none';
  }

  function textOf(el) {
    return (el && (el.innerText || el.textContent) || '').replace(/\s+/g, ' ').trim();
  }

  /** 页面上有没有"拦路"的东西：登录墙、安全验证、沟通次数用完。 */
  function blocker() {
    const body = textOf(document.body).slice(0, 6000);
    if (/今日沟通人数已达上限|今日沟通次数已用完|沟通次数已达上限/.test(body)) return 'quota';
    if (/安全验证|请完成验证|滑动验证|点击按钮进行验证/.test(body) && document.querySelector('[class*="verify"], [class*="captcha"], iframe[src*="captcha"]')) return 'captcha';
    if (document.querySelector('.sign-form, .login-dialog, [class*="login-dialog"]') && visible(document.querySelector('.sign-form, .login-dialog, [class*="login-dialog"]'))) return 'login';
    if (/登录查看完整内容|登录\/注册/.test(textOf(document.querySelector('.job-detail, .job-sec-text, main') || document.body)) && !document.querySelector('.user-nav, .nav-figure, [class*="user-avatar"]')) return 'login';
    return null;
  }

  function findChatButton() {
    const cands = Array.from(document.querySelectorAll(
      '.btn-startchat, .btn-chat, [ka*="startchat"], [class*="op-btn-chat"], a, button'
    )).filter(visible);
    let start = null;
    let cont = null;
    for (const el of cands) {
      const t = textOf(el);
      if (t === '立即沟通' || t === '打招呼' || t === '聊一聊') start = start || el;
      else if (t === '继续沟通') cont = cont || el;
    }
    return { start, cont };
  }

  const JD_SELECTORS = ['.job-detail-section .job-sec-text', '.job-sec-text', '.job-detail-box', '.job-detail'];

  function scrapeDetailNow() {
    const b = blocker();
    if (b) return { ok: false, reason: b };
    let body = '';
    for (const sel of JD_SELECTORS) {
      const n = document.querySelector(sel);
      if (n && textOf(n).length > 80) { body = (n.innerText || '').trim(); break; }
    }
    if (!body) return { ok: false, reason: 'no_jd' };
    const title = textOf(document.querySelector('.job-banner .name h1, .job-name, h1')) || document.title;
    const tags = Array.from(document.querySelectorAll('.job-keyword-list li, .job-tags span')).map(textOf).filter(Boolean);
    const company = textOf(document.querySelector('.company-info .name, .business-detail .name, .sider-company .company-name, [ka="job-detail-company_custompage"]'));
    const meta = textOf(document.querySelector('.job-banner .info-primary, .job-primary .info-primary'));
    const m = location.href.match(/job_detail\/([A-Za-z0-9~_-]+)\.html/);
    return {
      ok: true,
      url: location.href.split('?')[0],
      source_job_id: m ? m[1] : null,
      raw_text: [title, company, meta, tags.join('\n'), body].filter(Boolean).join('\n'),
    };
  }

  function findChatInput() {
    const sels = ['#chat-input', '.chat-input[contenteditable]', '.chat-editor [contenteditable="true"]',
      '[contenteditable="true"]', 'textarea'];
    for (const s of sels) {
      const n = Array.from(document.querySelectorAll(s)).find(visible);
      if (n) return n;
    }
    return null;
  }

  function fill(node, text) {
    node.focus();
    if (node.tagName === 'TEXTAREA' || node.tagName === 'INPUT') {
      const proto = node.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      Object.getOwnPropertyDescriptor(proto, 'value').set.call(node, text);
      node.dispatchEvent(new Event('input', { bubbles: true }));
      return true;
    }
    // contenteditable：execCommand 能触发编辑器自己的输入处理，比直接改 textContent 可靠
    const sel = window.getSelection();
    const range = document.createRange();
    range.selectNodeContents(node);
    sel.removeAllRanges();
    sel.addRange(range);
    const ok = document.execCommand && document.execCommand('insertText', false, text);
    if (!ok || !textOf(node)) {
      node.textContent = text;
      node.dispatchEvent(new InputEvent('input', { bubbles: true, data: text, inputType: 'insertText' }));
    }
    return Boolean(textOf(node));
  }

  function findSendButton() {
    const cands = Array.from(document.querySelectorAll(
      '.btn-send, .send-message, [class*="btn-send"], [class*="send-btn"], button'
    )).filter(visible);
    return cands.find((el) => /^发送$/.test(textOf(el))) || cands.find((el) => /send/i.test(String(el.className))) || null;
  }

  async function waitFor(fn, ms) {
    const t0 = Date.now();
    while (Date.now() - t0 < ms) {
      const v = fn();
      if (v) return v;
      await sleep(300);
    }
    return null;
  }

  /** 在当前页找到输入框，填话术并发送。聊天页和详情页内嵌对话框共用。 */
  async function sendInCurrentPage(message, waitMs) {
    const input = await waitFor(() => {
      const bb = blocker();
      if (bb) return { blocked: bb };
      const n = findChatInput();
      return n ? { node: n } : null;
    }, waitMs);
    if (!input) return { ok: false, reason: 'no_input' };
    if (input.blocked) return { ok: false, reason: input.blocked };
    await sleep(rand(500, 1100));
    if (!fill(input.node, message)) return { ok: false, reason: 'fill_failed' };
    await sleep(rand(400, 900));
    const send = findSendButton();
    if (send) {
      send.click();
    } else {
      for (const type of ['keydown', 'keypress', 'keyup']) {
        input.node.dispatchEvent(new KeyboardEvent(type, { key: 'Enter', code: 'Enter', keyCode: 13, which: 13, bubbles: true }));
      }
    }
    await sleep(1500);
    const left = textOf(findChatInput());
    if (left && left.length > 5 && message.startsWith(left.slice(0, 5))) return { ok: false, reason: 'send_not_confirmed' };
    return { ok: true };
  }

  /** 点完「立即沟通」后弹出的对话框里的「继续沟通」（跳去聊天页） */
  function findDialogContinue() {
    const dialogs = Array.from(document.querySelectorAll('.dialog-wrap, .greet-boss-dialog, [class*="dialog"], [class*="popup"]')).filter(visible);
    for (const d of dialogs) {
      const btn = Array.from(d.querySelectorAll('a, button, span')).filter(visible).find((e) => textOf(e) === '继续沟通');
      if (btn) return btn;
    }
    return null;
  }

  /**
   * 打招呼。BOSS 现行交互有两种：
   *   A. 点「立即沟通」→ 平台自动发出账号的默认招呼语 → 弹框「已向BOSS发送消息 / 继续沟通」
   *      → 点「继续沟通」跳到聊天页，在那里发我们的话术（跨页面，由后台接力：返回 navigating）
   *   B. 点「立即沟通」→ 详情页右侧直接出现聊天输入框 → 当场发送
   * 已经沟通过的岗位按钮是「继续沟通」，直接跳过，不重复打扰 HR。
   */
  async function greetNow(message, retry = false) {
    const b = blocker();
    if (b) return { ok: false, reason: b };
    const { start, cont } = findChatButton();
    if (!start && cont) {
      if (!retry) return { ok: true, already: true, note: '此前已沟通过' };
      // 补发自定义话术（P1-6）：上次只发出了平台默认招呼语，按钮已变成「继续沟通」。
      // 不重复点「立即沟通」（那会再发一次默认招呼语），直接进聊天页发话术。
      cont.click();
      return { ok: true, navigating: true, note: '已沟通过，补发自定义话术' };
    }
    if (!start) return { ok: false, reason: 'no_button' };

    await sleep(rand(600, 1400));
    const startPath = location.pathname;
    start.click();

    const next = await waitFor(() => {
      const bb = blocker();
      if (bb) return { blocked: bb };
      if (location.pathname !== startPath) return { navigated: true };
      const dlg = findDialogContinue();
      if (dlg) return { dialog: dlg };
      const n = findChatInput();
      return n ? { input: n } : null;
    }, 10000);
    if (!next) return { ok: false, reason: 'no_input' };
    if (next.blocked) return { ok: false, reason: next.blocked };
    if (next.dialog) {
      await sleep(rand(500, 1000));
      next.dialog.click();
      return { ok: true, navigating: true };
    }
    if (next.navigated) return { ok: true, navigating: true };
    return sendInCurrentPage(message, 3000);
  }

  /**
   * 执行一条用户已同意的 HR 请求：在聊天页里找到对应会话 → 发回复 → 需要时点平台的「发简历」。
   * 只在用户同意之后才会被调用（后端 hr_action.status = approved）。
   */
  async function hrAct({ title, kind, reply }) {
    const b = blocker();
    if (b) return { ok: false, reason: b };
    const key = String(title || '').slice(0, 8);
    const item = await waitFor(() => Array.from(document.querySelectorAll('.user-list li, [class*=friend-content], li[role=listitem]'))
      .find((li) => key && textOf(li).includes(key)), 10000);
    if (!item) return { ok: false, reason: 'no_conversation' };
    item.click();
    await sleep(rand(2000, 3000));
    if (reply) {
      const r = await sendInCurrentPage(reply, 8000);
      if (!r.ok) return r;
    }
    if (kind === 'resume') {
      await sleep(rand(800, 1500));
      const btn = Array.from(document.querySelectorAll('span, a, button, div')).filter(visible)
        .find((el) => /^(发简历|发送简历)$/.test(textOf(el)));
      if (!btn) return { ok: false, reason: 'no_resume_button' };
      btn.click();
      const confirmBtn = await waitFor(() => Array.from(document.querySelectorAll('button, span, a')).filter(visible)
        .find((el) => /^(确定|确认|发送)$/.test(textOf(el)) && el.closest('[class*=dialog], [class*=pop], [class*=modal]')), 5000);
      if (confirmBtn) { await sleep(rand(400, 800)); confirmBtn.click(); }
    }
    return { ok: true };
  }

  chrome.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (!msg || !msg.type) return undefined;
    if (msg.type === 'ap-scrape-detail') {
      try { reply(scrapeDetailNow()); } catch (e) { reply({ ok: false, reason: String(e) }); }
      return true;
    }
    if (msg.type === 'ap-greet') {
      greetNow(String(msg.message || ''), Boolean(msg.retry)).then(reply).catch((e) => reply({ ok: false, reason: String(e) }));
      return true;
    }
    if (msg.type === 'ap-chat-send') {
      sendInCurrentPage(String(msg.message || ''), 15000).then(reply).catch((e) => reply({ ok: false, reason: String(e) }));
      return true;
    }
    if (msg.type === 'ap-hr-act') {
      hrAct(msg).then(reply).catch((e) => reply({ ok: false, reason: String(e) }));
      return true;
    }
    if (msg.type === 'ap-state') {
      reply({ ok: true, blocker: blocker(), ...(() => { const b = findChatButton(); return { canStart: !!b.start, contacted: !!b.cont }; })() });
      return true;
    }
    return undefined;
  });

  if (globalThis.__JOB_AGENT_TEST__) {
    globalThis.__jobAgentAutopilotTest = { blocker, findChatButton, scrapeDetailNow, findChatInput, findSendButton, fill, findDialogContinue, greetNow, sendInCurrentPage };
  }
})();
