/* Autopilot 工作区（Codex 式三栏，全屏）
   左：任务（像会话列表）+ 简历选择 + 其他页面入口
   中：对话为主 —— 你说的话、agent 回复、每轮运行结果卡片都在一条时间线里；「岗位流」切到原 Autopilot 面板
   右：实时进度 —— 状态、今日额度、步骤、当前任务进度、日志
*/
(function () {
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const api = async (u, o) => { const r = await fetch(u, o); if (!r.ok) { const t = await r.text().catch(() => ''); throw new Error(`HTTP ${r.status} ${t.slice(0, 120)}`); } return r.json(); };
  const tm = (s) => new Date(s).toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit' });
  const IC = {
    play: '<svg viewBox="0 0 24 24"><path d="M7 5l12 7-12 7z"/></svg>',
    pause: '<svg viewBox="0 0 24 24"><path d="M8 5v14M16 5v14"/></svg>',
    gear: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.6 1.6 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.6 1.6 0 0 0-2.7 1.1V21a2 2 0 1 1-4 0v-.1A1.6 1.6 0 0 0 7 19.4a1.6 1.6 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1A1.6 1.6 0 0 0 1.3 14H1a2 2 0 1 1 0-4h.1A1.6 1.6 0 0 0 2.6 7a1.6 1.6 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1A1.6 1.6 0 0 0 7 2.6V2.5a2 2 0 1 1 4 0v.1a1.6 1.6 0 0 0 1 1.5"/></svg>',
    plus: '<svg viewBox="0 0 24 24"><path d="M12 5v14M5 12h14"/></svg>',
    send: '<svg viewBox="0 0 24 24"><path d="M12 19V5M5 12l7-7 7 7"/></svg>',
    bolt: '<svg viewBox="0 0 24 24"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>',
  };
  const NAV = {
    resumes: '<svg viewBox="0 0 24 24"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5M9 13h6M9 17h4"/></svg>',
    jobs: '<svg viewBox="0 0 24 24"><rect x="3" y="7" width="18" height="13" rx="2.5"/><path d="M9 7V5.5A1.5 1.5 0 0 1 10.5 4h3A1.5 1.5 0 0 1 15 5.5V7M3 12.5h18"/></svg>',
    match: '<svg viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><circle cx="12" cy="12" r="5"/><circle cx="12" cy="12" r="1"/></svg>',
    workbench: '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2.5"/><path d="M3 9h18M9 9v11"/></svg>',
    radar: '<svg viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/></svg>',
    review: '<svg viewBox="0 0 24 24"><path d="M12 3l2.6 5.3 5.9.9-4.3 4.1 1 5.8L12 16.4 6.8 19.1l1-5.8L3.5 9.2l5.9-.9z"/></svg>',
  };
  let lastStage = null, lastId = 0, convId = null, busy = false, tab = 'chat', state = {};

  function build() {
    const view = $('#view-autopilot'); const apx = view && $('.apx', view);
    if (!apx || $('.ws', view)) return;
    document.querySelectorAll('.st-grid').forEach((n) => n.remove());
    const ws = document.createElement('div'); ws.className = 'ws';
    ws.innerHTML = `

      <section class="ws-m">
        <header class="ws-top">
          <div class="ws-title"><b id="ws-title">Autopilot</b><span id="ws-pill" class="ws-pill">—</span><select id="ws-conv" class="ws-conv" title="历史会话"><option value="">新任务</option></select></div>
          <div class="ws-seg"><button data-tab="chat" class="on">对话</button><button data-tab="feed">岗位流</button></div>
          <div class="ws-acts">
            <button class="ws-btn" id="ws-run">${IC.play}跑一轮</button>
            <button class="ws-btn ghost" id="ws-toggle">${IC.pause}暂停</button>
            <button class="ws-btn ghost icon" id="ws-set" title="设置">${IC.gear}</button>
          </div>
        </header>
        <div class="ws-body">
          <div class="ws-chat" id="ws-chat"><div id="ws-hr-banner" style="display:none;position:sticky;top:0;z-index:5;padding:6px 12px;background:#fff7e6;border-bottom:1px solid #f0d9a8"><button id="ws-hr-open" style="border:1px solid #d4a017;background:#fff;border-radius:8px;padding:6px 10px;font-size:12.5px;cursor:pointer">有 HR 回复等你确认 · 去处理</button></div><div class="ws-thread" id="ws-thread"></div></div>
          <div class="ws-feed" id="ws-feed" hidden></div>
        </div>
        <footer class="ws-comp">
          <div class="ws-chips">
            <button>今天不设上限</button><button>今天多打 10 个</button><button>今天先别打招呼</button><button>恢复默认</button>
          </div>
          <form id="ws-form" class="ws-box">
            <textarea id="ws-input" rows="1" placeholder="告诉 Autopilot 目标城市、方向和数量"></textarea>
            <button class="ws-send" id="ws-send">${IC.send}</button>
          </form>
        </footer>
      </section>
      <aside class="ws-r">
        <div class="ws-now">
          <span class="ws-dot" id="ws-dot"></span>
          <div><b id="ws-stage">—</b><small id="ws-sub">—</small></div>
        </div>
        <div class="ws-ring">
          <svg viewBox="0 0 120 120"><circle cx="60" cy="60" r="50" class="bg"/><circle cx="60" cy="60" r="50" class="fg" id="ws-ring"/></svg>
          <div><b id="ws-sent">0</b><small id="ws-cap">/ 0 今日招呼</small></div>
        </div>
        <div class="ws-cap">这一轮</div>
        <ol class="ws-steps" id="ws-steps"></ol>
        <div class="ws-cap">任务进度</div>
        <div id="ws-mprog" class="ws-mprog"></div>
        <div class="ws-cap">日志</div>
        <div class="ws-log" id="ws-log"></div>
      </aside>`;
    view.prepend(ws);
    const left = document.createElement('aside'); left.className = 'ws-l'; left.id = 'ws-left';
    left.innerHTML = `
      <div class="ws-brand"><img src="./logo96.png" alt=""><b>小新求职</b></div>
      <button class="ws-new" id="ws-new">${IC.plus}新任务</button>
      <button class="ws-nav-item on" data-go="autopilot">${IC.bolt}<span>Autopilot</span></button>
      <div class="ws-cap ws-fold" id="ws-fold"><span>任务</span><i id="ws-mcount"></i><svg class="chev" viewBox="0 0 24 24"><path d="M6 9l6 6 6-6"/></svg></div>
      <div id="ws-missions" class="ws-missions"></div>
      <div class="ws-grow"></div>
      <div class="ws-cap">投递用的简历</div>
      <select id="ws-resume" class="ws-select"></select>
      <div class="ws-cap">工具</div>
      <nav class="ws-nav">
        <button class="ws-nav-item" data-go="resumes">${NAV.resumes}<span>简历</span></button>
        <button class="ws-nav-item" data-go="jobs">${NAV.jobs}<span>岗位库</span></button>
        <button class="ws-nav-item" data-go="match">${NAV.match}<span>匹配</span></button>
        <button class="ws-nav-item" data-go="workbench">${NAV.workbench}<span>投递工作台</span></button>
        <button class="ws-nav-item" data-go="radar">${NAV.radar}<span>官网发现</span></button>
        <button class="ws-nav-item" data-go="review">${NAV.review}<span>能力建议</span></button>
        <button class="ws-nav-item" data-go="interview">${NAV.review}<span>面试准备</span></button>
      </nav>`;
    document.querySelector('.app').prepend(left);
    $('#ws-feed').appendChild(apx);
    document.body.classList.add('ws-on');
    wire(); loadLeft(); loadConv(); tick(); refreshHr(); loadSuggestion();
    setInterval(tick, 3000); setInterval(loadLeft, 20000); setInterval(refreshHr, 15000); setInterval(loadSuggestion, 30000);
    // 只在 Autopilot 视图时全屏
    document.querySelectorAll('.view').forEach((v) => new MutationObserver(markNav).observe(v, { attributes: true, attributeFilter: ['class'] }));
    markNav();
    // 「对话」「概览」已并入 Autopilot：旧链接直接跳回来
    ['chat', 'home'].forEach((v) => { const sec = document.getElementById('view-' + v); if (sec && sec.classList.contains('active')) go('autopilot'); });
    window.addEventListener('hashchange', () => { if (/^#(chat|home)$/.test(location.hash)) go('autopilot'); });
  }


  // ---- 岗位库：粘贴 JD 折叠 + 本地搜索 ----
  function wirePages() {
    const add = $('#pg-add-jd'), box = $('#pg-jd-box');
    if (add && box) {
      add.onclick = () => { box.hidden = !box.hidden; if (!box.hidden) $('#jd-text').focus(); };
      $('#pg-jd-cancel').onclick = () => { box.hidden = true; };
      $('#btn-ingest').addEventListener('click', () => setTimeout(() => { if (/入库|成功|已/.test($('#ingest-status').textContent)) box.hidden = true; }, 4000));
    }
    const q = $('#pg-job-q'), list = $('#job-list');
    if (q && list) {
      const apply = () => { const k = q.value.trim().toLowerCase(); list.querySelectorAll(':scope>.item').forEach((it) => it.classList.toggle('pg-hide', !!k && !it.textContent.toLowerCase().includes(k))); };
      q.addEventListener('input', apply); new MutationObserver(apply).observe(list, { childList: true });
    }
    const rl = $('#resume-list');
    if (rl) { const mark = () => rl.querySelectorAll(':scope>.item').forEach((it) => it.classList.toggle('pg-main', [...it.querySelectorAll('.badge')].some((b) => b.textContent.trim() === '主简历'))); new MutationObserver(mark).observe(rl, { childList: true }); mark(); }
    const up = $('#upload-zone'), f = $('#resume-file');
    if (up && f) up.addEventListener('click', (e) => { if (e.target === up || e.target.closest('.pg-upload-t,svg')) f.click(); });
  }


  // ---- 匹配 / 工作台 / 发现 / 建议：统一页面外壳（不改 app.js 依赖的 id） ----
  const PAGE_META = {
    match: ['匹配', '硬门槛先过滤，通过的才按技能和经验排序'],
    workbench: ['投递工作台', '一个岗位的全部动作：匹配结论、定制简历、沟通记录'],
    radar: ['官网发现', '去公司官网招聘页找 BOSS 上没有的岗位'],
    review: ['能力建议', '按目标岗位的缺口改写简历，看先学什么'],
  };
  function shellPages() {
    Object.entries(PAGE_META).forEach(([v, [t, sub]]) => {
      const sec = document.getElementById('view-' + v); if (!sec || sec.dataset.pg) return; sec.dataset.pg = '1';
      const wrap = document.createElement('div'); wrap.className = 'pg pg-auto pg-' + v;
      const old = sec.querySelector(':scope>.page-head');
      const head = document.createElement('header'); head.className = 'pg-head';
      head.innerHTML = `<div><h1>${t}</h1><p class="pg-sub">${sub}</p></div><div class="pg-acts"></div>`;
      if (old) { const tip = old.querySelector('p'); if (tip) { tip.className = 'pg-tip'; } old.remove(); if (tip) head.querySelector('div').appendChild(tip); }
      while (sec.firstChild) wrap.appendChild(sec.firstChild);
      wrap.prepend(head); sec.appendChild(wrap);
    });
    // 匹配：主按钮搬到页头；说明卡默认收起
    const acts = (v) => document.querySelector(`.pg-${v} .pg-acts`);
    const mv = (id, v) => { const b = document.getElementById(id); if (b && acts(v)) { b.classList.add('pg-btn'); acts(v).appendChild(b); } };
    mv('btn-relax', 'match'); mv('btn-match', 'match'); mv('btn-review', 'review'); mv('discover-run-btn', 'radar');
    ['btn-match', 'btn-review', 'discover-run-btn'].forEach((id) => document.getElementById(id)?.classList.add('primary'));
    const me = document.getElementById('match-empty');
    if (me && !me.querySelector('details')) { const h3 = me.querySelector('h3'); const d = document.createElement('details'); d.className = 'pg-explain'; d.innerHTML = '<summary>匹配是怎么算的？</summary>'; [...me.querySelector('.empty-state').children].forEach((c) => { if (c !== h3) d.appendChild(c); }); h3?.remove(); me.querySelector('.empty-state').appendChild(d); }
    // 发现：「抓取 / 消息监控」说明已由 Autopilot 接管，收起
    document.querySelectorAll('.pg-radar .auto-panel').forEach((p) => p.classList.add('pg-collapsed-note'));
    const rw = document.querySelector('.pg-radar');
    if (rw) {
      const dp = document.getElementById('discover-panel'), sp = document.getElementById('search-panel'), head = rw.querySelector('.pg-head'), vd = document.getElementById('radar-verdict');
      if (dp && head) head.after(dp);            // 官网直达放最上面
      if (vd && dp) dp.after(vd);
      if (sp && !sp.dataset.fold) {                // 搜索 API 教程折叠起来
        sp.dataset.fold = '1';
        const fold = () => { const st = (document.getElementById('search-status') || {}).textContent || ''; sp.classList.toggle('pg-fold', /未配置/.test(st)); };
        new MutationObserver(fold).observe(sp, { subtree: true, childList: true, characterData: true }); fold();
        sp.querySelector('.panel-head')?.addEventListener('click', () => sp.classList.toggle('pg-open'));
      }
    }
    // 工作台：打开按钮跟着下拉一起
    document.getElementById('btn-wb-load')?.classList.add('pg-btn', 'primary');
    // 建议页的简历下拉默认选主简历
    setTimeout(() => { const rs = document.getElementById('review-resume'), def = document.getElementById('ws-resume'); if (rs && !rs.value && def && def.value) { rs.value = def.value; rs.dispatchEvent(new Event('change')); } }, 1500);
  }

  function wire() {
    try { shellPages(); } catch (e) { console.warn(e); }
    try { wirePages(); } catch (e) { console.warn(e); }
    document.querySelectorAll('#ws-left [data-go]').forEach((b) => b.onclick = () => go(b.dataset.go));
    const fold = $('#ws-fold'); let folded = localStorage.getItem('ws-fold') === '1';
    const applyFold = () => { $('#ws-missions').classList.toggle('folded', folded); fold.classList.toggle('folded', folded); };
    fold.onclick = () => { folded = !folded; localStorage.setItem('ws-fold', folded ? '1' : '0'); applyFold(); }; applyFold();
    document.querySelectorAll('.ws-seg button').forEach((b) => b.onclick = () => setTab(b.dataset.tab));
    const _hro = $('#ws-hr-open'); if (_hro) _hro.onclick = () => { setTab('feed'); setTimeout(() => document.getElementById('apx-hr')?.scrollIntoView({ block: 'start' }), 120); };
    document.querySelectorAll('.ws-chips button').forEach((b) => b.onclick = () => send(b.textContent));
    $('#ws-form').onsubmit = (e) => { e.preventDefault(); send(); };
    const inp = $('#ws-input');
    inp.addEventListener('keydown', (e) => { if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); } });
    inp.addEventListener('input', () => { inp.style.height = 'auto'; inp.style.height = Math.min(160, inp.scrollHeight) + 'px'; });
    $('#ws-new').onclick = () => { go('autopilot'); setTab('chat'); convId = null; const sel = $('#ws-conv'); if (sel) sel.value = ''; clearThread(); welcome(); inp.value = ''; inp.style.height = 'auto'; inp.focus(); };
    $('#ws-run').onclick = async () => { try { const r = await api('/api/autopilot/run-now', { method: 'POST' }); sys(r.busy ? '正在跑一轮，等它结束再点' : '已通知扩展立即跑一轮，右边能看到进度'); } catch (e) { sys('跑不起来：' + e.message, 'err'); } };
    $('#ws-toggle').onclick = async () => { try { await api('/api/autopilot/goal', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: !state.enabled }) }); tick(); } catch (e) { sys(e.message, 'err'); } };
    $('#ws-set').onclick = () => { const b = document.getElementById('apx-open-settings'); if (b) b.click(); };
    $('#ws-resume').onchange = async (e) => { await fetch(`/api/resumes/${e.target.value}/default`, { method: 'PUT' }); sys('已切换投递简历，下一轮生效'); };
    const _convSel = $('#ws-conv'); if (_convSel) _convSel.onchange = (e) => { const v = e.target.value; if (!v) { convId = null; clearThread(); welcome(); } else { loadConv(Number(v)); } };
  }
  function go(v) {
    const t = document.querySelector(`.tab[data-view="${v}"]`); if (t) t.click(); else location.hash = '#' + v;
    markNav();
  }
  function markNav() {
    const act = document.querySelector('.view.active'); const v = act ? act.id.replace('view-', '') : 'autopilot';
    document.querySelectorAll('#ws-left [data-go]').forEach((b) => b.classList.toggle('on', b.dataset.go === v));
    document.body.classList.toggle('ws-ap', v === 'autopilot');
  }
  function setTab(t) {
    tab = t; document.querySelectorAll('.ws-seg button').forEach((b) => b.classList.toggle('on', b.dataset.tab === t));
    $('#ws-chat').hidden = t !== 'chat'; $('#ws-feed').hidden = t !== 'feed';
    if (t === 'feed' && window.apxReload) window.apxReload();
  }

  async function loadLeft() {
    try {
      const r = await api('/api/resumes'); const items = (r.items || []).filter((x) => x.parse_status === 'done');
      const sel = $('#ws-resume'); const cur = sel.value;
      sel.innerHTML = items.map((x) => `<option value="${x.id}" ${x.is_default ? 'selected' : ''}>${esc((x.file_name || '#' + x.id).replace(/\.(pdf|docx)$/i, ''))}</option>`).join('');
      if (cur && !items.some((x) => x.is_default)) sel.value = cur;
    } catch (e) { /* */ }
    try {
      const m = await api('/api/autopilot/missions'); const ms = m.items || [];
      const html = ms.slice(0, 12).map((x) => {
        const tgt = x.target ?? x.count ?? 0; const pct = Math.min(100, (x.sent || 0) / Math.max(1, tgt) * 100);
        return `<div class="ws-ms ${x.status}" data-mid="${x.id}"><div class="ws-ms-h"><b>${esc(x.city)}</b><span>${x.sent || 0}/${tgt}</span></div>
          <div class="ws-ms-d">${esc(String(x.direction || '').split('/').slice(0, 3).join(' · '))}</div>
          <i class="ws-ms-bar"><i style="width:${pct}%"></i></i></div>`;
      }).join('');
      $('#ws-mcount').textContent = ms.filter((x) => x.status === 'active').length || '';
      $('#ws-missions').innerHTML = html || '<p class="ws-empty">还没有任务。点「新任务」或在对话里直接说。</p>';
      $('#ws-mprog').innerHTML = ms.filter((x) => x.status === 'active').slice(0, 4).map((x) => {
        const tgt = x.target ?? 0; return `<div class="ws-mp"><span>${esc(x.city)}</span><i><i style="width:${Math.min(100, (x.sent || 0) / Math.max(1, tgt) * 100)}%"></i></i><em>${x.sent || 0}/${tgt}</em></div>`;
      }).join('') || '<p class="ws-empty">没有进行中的任务</p>';
      const act = ms.filter((x) => x.status === 'active');
      $('#ws-title').textContent = act.length ? `${[...new Set(act.map((x) => x.city))].join(' / ')} · 打招呼 ${act.reduce((a, x) => a + (x.target || 0), 0)} 个` : 'Autopilot';
    } catch (e) { /* */ }
  }

  async function loadSuggestion() {
    try {
      const s = await api('/api/autopilot/suggestions');
      const inp = document.querySelector('#ws-input');
      if (inp && s.placeholder) inp.placeholder = s.placeholder;
      const chips = document.querySelector('.ws-chips');
      if (chips && !chips.querySelector('[data-brief]')) {
        const bb = document.createElement('button'); bb.dataset.brief = '1'; bb.textContent = '今日简报';
        bb.onclick = async () => { try { const d = await api('/api/brief/today'); msg('bot', d.text); } catch (e) { sys('简报加载失败：' + e.message, 'err'); } };
        chips.append(bb);
      }
      if (chips && !chips.querySelector('[data-diag]')) {
        const db = document.createElement('button'); db.dataset.diag = '1'; db.textContent = '扩展诊断';
        db.onclick = async () => { try { const d = await api('/api/autopilot/extension-health'); msg('bot', d.summary); } catch (e) { sys('诊断失败：' + e.message, 'err'); } };
        chips.append(db);
      }
      if (chips && s.text && !chips.querySelector('[data-suggested]')) {
        const b = document.createElement('button');
        b.dataset.suggested = '1';
        b.textContent = (s.chips && s.chips[0] && s.chips[0].label) || s.text;
        b.onclick = () => send(s.text);
        chips.prepend(b);
      }
    } catch (e) { /* 画像/历史不足时保留通用占位 */ }
  }
  async function refreshHr() {
    try {
      const d = await api('/api/autopilot/dashboard?limit=1');
      const n = ((d.hr_actions || []).filter((a) => a.status === 'review')).length;
      const bar = $('#ws-hr-banner'); if (!bar) return;
      bar.style.display = n ? 'block' : 'none';
      const b = $('#ws-hr-open'); if (b) b.textContent = `有 ${n} 条 HR 回复等你确认 · 去处理`;
    } catch (e) { /* 忽略刷新失败 */ }
  }
  function clearThread() { const th = $('#ws-thread'); if (th) th.innerHTML = ''; }
  async function loadConv(preferId) {
    clearThread();
    let items = [];
    try { const l = await api('/api/chat'); items = l.items || []; } catch (e) { /* ignore */ }
    const sel = $('#ws-conv');
    if (sel) {
      sel.innerHTML = '<option value="">新任务</option>' + items.map((c) =>
        `<option value="${c.id}">${esc((c.title || '未命名').slice(0, 16))}</option>`).join('');
    }
    const want = preferId != null ? preferId : (items[0] && items[0].id);
    if (!want) { convId = null; if (sel) sel.value = ''; return welcome(); }
    convId = want; if (sel) sel.value = String(want);
    try {
      const d = await api('/api/chat/' + want);
      (d.messages || []).slice(-20).forEach((m) => msg(m.role === 'user' ? 'user' : 'bot', m.content, m.created_at));
      if (!(d.messages || []).length) welcome();
    } catch (e) { welcome(); }
  }
  function welcome() {
    msg('bot', '我是 Autopilot。告诉我要投什么方向、哪些城市、打多少个招呼，我会去 BOSS 搜岗位、判断匹配度、发招呼；HR 要简历、电话、微信或约面试时会先问你。\n也可以随时说「今天不设上限」「今天先别打招呼」。');
  }
  function msg(role, text, at) {
    const th = $('#ws-thread'); const d = document.createElement('div'); d.className = 'ws-msg ' + role;
    d.innerHTML = (role === 'bot' ? '<span class="ws-av">' + IC.bolt + '</span>' : '') + `<div class="ws-bub">${esc(text).replace(/\n/g, '<br>')}${at ? `<time>${tm(at)}</time>` : ''}</div>`;
    th.appendChild(d); $('#ws-chat').scrollTop = 1e9; return d;
  }
  function jobCards(jobs) {
    if (!jobs || !jobs.length) return;
    const wrap = document.createElement('div'); wrap.className = 'ws-jobs';
    wrap.innerHTML = jobs.map((j) => {
      const dec = j.decision === 'reject' ? 'reject' : j.decision === 'confirm' ? 'confirm' : 'pass';
      const label = j.decision === 'reject' ? '不匹配' : j.decision === 'confirm' ? '待确认' : '推荐';
      const score = j.score != null ? ` · ${Math.round(j.score)}分` : '';
      const rtext = j.reason || (Array.isArray(j.reasons) ? j.reasons[0] : '');
      return `<div class="ws-job ${dec}"><div class="ws-job-h"><b>${esc(j.title || '岗位')}</b><span>${j.city ? esc(j.city) : '城市未标'}${score}</span></div>${rtext ? `<small>${esc(rtext)}</small>` : ''}<div class="ws-job-a"><span class="badge">${label}</span><button data-workbench="${Number(j.job_id) || 0}">打开工作台</button></div></div>`;
    }).join('');
    $('#ws-thread').appendChild(wrap);
    $('#ws-chat').scrollTop = 1e9;
  }
  function sys(text, lv) { const d = document.createElement('div'); d.className = 'ws-sys ' + (lv || ''); d.textContent = text; $('#ws-thread').appendChild(d); $('#ws-chat').scrollTop = 1e9; }
  function runCard(ev) {
    const d = document.createElement('div'); d.className = 'ws-run'; d.innerHTML = `<span>${IC.bolt}</span><div><b>${esc(ev.text)}</b><small>${tm(ev.at)} · 扩展</small></div>`;
    $('#ws-thread').appendChild(d); $('#ws-chat').scrollTop = 1e9;
  }

  function planLabel(t) { return ({ search: '检索岗位', discover: '官网发现', tailor: '定制简历', update_profile: '更新偏好', reply: '汇总回复' })[t] || t; }
  function renderPlanCard(plan) {
    const th = $('#ws-thread'); const wrap = document.createElement('div');
    wrap.className = 'ws-plan'; wrap.dataset.plan = String(plan.id);
    wrap.innerHTML = `<div class="ws-plan-h"><b>执行计划 #${plan.id}</b><span>确认后才会执行</span></div>
      <div class="ws-plan-goal">${esc(plan.goal || '')}</div>
      <ol class="ws-plan-steps">${(plan.steps || []).map((s) => `<li><b>${esc(planLabel(s.type))}</b>${s.needs_confirm ? '<em>需确认</em>' : ''}<small>${esc(s.why || '')}${s.run_if && s.run_if !== 'always' ? ' · 条件：' + esc(s.run_if === 'empty_results' ? '无结果时' : '有结果时') : ''}</small></li>`).join('')}</ol>
      <div class="ws-plan-actions"><button class="ws-btn ghost" data-plan-cancel="1">取消</button><button class="ws-btn" data-plan-run="1">确认执行</button></div>`;
    th.appendChild(wrap); $('#ws-chat').scrollTop = 1e9;
    const runBtn = wrap.querySelector('[data-plan-run]'), cancelBtn = wrap.querySelector('[data-plan-cancel]');
    cancelBtn.onclick = async () => {
      cancelBtn.disabled = true; runBtn.disabled = true;
      try { await api(`/api/agent/plans/${plan.id}/cancel`, { method: 'POST' }); } catch (e) { /* 本地仍标记取消 */ }
      wrap.classList.add('cancelled'); wrap.querySelector('.ws-plan-actions').innerHTML = '<span>已取消（不会执行）</span>';
    };
    runBtn.onclick = async () => {
      runBtn.disabled = true; cancelBtn.disabled = true; runBtn.textContent = '执行中…';
      try {
        await api(`/api/agent/plans/${plan.id}/execute`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ confirm: true }) });
        let ticks = 0;
        const timer = setInterval(async () => {
          ticks++;
          try {
            const d = await api('/api/agent/plans/' + plan.id);
            if (d.status === 'done') {
              clearInterval(timer); wrap.querySelector('.ws-plan-actions').innerHTML = '<span class="ws-plan-done">已完成</span>';
              if (d.result && d.result.reply) msg('bot', d.result.reply);
              loadLeft(); refreshHr();
            } else if (d.status === 'failed' || d.status === 'cancelled') {
              clearInterval(timer); wrap.querySelector('.ws-plan-actions').innerHTML = `<span class="ws-plan-err">${esc(d.error || d.status)}</span>`;
            }
          } catch (e) { /* 轮询失败继续重试 */ }
          if (ticks > 150) clearInterval(timer);
        }, 2000);
      } catch (e) { runBtn.disabled = false; cancelBtn.disabled = false; runBtn.textContent = '确认执行'; sys('计划执行失败：' + e.message, 'err'); }
    };
  }
  async function send(preset) {
    const inp = $('#ws-input'); const text = (preset || inp.value).trim(); if (!text || busy) return;
    busy = true; inp.value = ''; inp.style.height = 'auto'; setTab('chat'); msg('user', text);
    const p = msg('bot', '…'); p.classList.add('typing');
    try {
      if (!preset) {
        try {
          const pv = await api('/api/agent/plans', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message: text }) });
          if (pv && pv.needs_plan) { p.remove(); renderPlanCard(pv); busy = false; return; }
        } catch (e) { /* 预览不可用时回退直接对话 */ }
      }
      const r = await api('/api/chat', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ message: text, conversation_id: convId }) });
      convId = r.conversation_id || convId; p.classList.remove('typing');
      $('.ws-bub', p).innerHTML = esc(r.reply || '（没有回复）').replace(/\n/g, '<br>');
      jobCards(r.jobs || []);
      const sel = $('#ws-conv');
      if (sel && convId) {
        if (![...sel.options].some((o) => o.value === String(convId))) {
          const o = document.createElement('option'); o.value = String(convId); o.textContent = text.slice(0, 16); sel.insertBefore(o, sel.children[1] || null);
        }
        sel.value = String(convId);
      }
      const route = (r.trace && r.trace.route) || r.route;
      if (['settings', 'mission', 'constraint'].includes(route)) { loadLeft(); tick(); }
    } catch (e) { p.classList.remove('typing'); p.classList.add('err'); $('.ws-bub', p).textContent = '出错了：' + e.message; }
    busy = false;
  }

  const STEPS = [['搜索岗位', '搜索'], ['判断岗位', '判断'], ['补全', '补全'], ['打招呼', '打招呼'], ['回复 HR', '回复'], ['同步 HR 回复', '同步'], ['完成', '完成']];
  async function tick() {
    let r; try { r = await api('/api/autopilot/live?after=' + lastId); } catch (e) {
      $('#ws-stage').textContent = '连不上后端'; $('#ws-sub').textContent = '后端重启后会自动恢复'; $('#ws-dot').className = 'ws-dot err'; return;
    }
    state = r;
    for (const ev of r.events || []) if (ev.stage) lastStage = ev.stage;
    if (!r.running && lastStage !== '完成') { /* keep */ }
    r.stage = r.stage || lastStage;
    const log = $('#ws-log'); const first = lastId === 0;
    for (const ev of r.events || []) {
      lastId = Math.max(lastId, ev.id);
      const d = document.createElement('div'); d.className = 'ws-ev ' + ev.level; d.innerHTML = `<time>${tm(ev.at)}</time><p>${esc(ev.text)}</p>`; log.prepend(d);
      if (!first && (ev.stage === '完成' || ev.level === 'error')) runCard(ev);
    }
    while (log.children.length > 150) log.lastChild.remove();
    const running = r.running;
    $('#ws-stage').textContent = running ? (r.stage || '运行中') : (r.enabled ? '空闲' : '已暂停');
    const ext = r.extension || {};
    $('#ws-sub').textContent = `${ext.online ? '扩展在线' : '扩展离线'}${ext.version ? ' v' + ext.version : ''}${r.last_run ? ' · 上一轮 ' + tm(r.last_run.started_at) : ''}`;
    $('#ws-dot').className = 'ws-dot ' + (running ? 'run' : r.enabled ? 'idle' : 'off');
    $('#ws-pill').textContent = running ? '运行中' : r.enabled ? '自动' : '已暂停'; $('#ws-pill').className = 'ws-pill ' + (running ? 'run' : r.enabled ? 'on' : 'off');
    $('#ws-toggle').innerHTML = r.enabled ? IC.pause + '暂停' : IC.play + '开启';
    const q = r.quota || {}; const cap = q.cap || 1;
    $('#ws-sent').textContent = q.sent ?? 0; $('#ws-cap').textContent = q.unlimited ? '今日招呼 · 不设上限' : `/ ${q.cap} 今日招呼`;
    const C = 2 * Math.PI * 50; const ring = $('#ws-ring'); ring.style.strokeDasharray = C; ring.style.strokeDashoffset = C * (1 - Math.min(1, (q.sent || 0) / cap));
    const cur = STEPS.findIndex(([k]) => (r.stage || '').startsWith(k.slice(0, 2)));
    $('#ws-steps').innerHTML = STEPS.map(([k, s], i) => `<li class="${running && i === cur ? 'cur' : running && i < cur ? 'done' : ''}">${s}</li>`).join('');
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', build); else build();
})();
