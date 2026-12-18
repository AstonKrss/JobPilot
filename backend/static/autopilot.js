/* Autopilot 看板（交互版）
 *
 * 所有外部文本（岗位名、公司、HR 消息、话术）一律经 esc() 转义后才进 innerHTML。
 * 后端没重启时接口是 404：页面不报一堆红字，而是给出明确的"重启后端"引导卡片。
 */
(() => {
  const $ = (id) => document.getElementById(id);
  const root = $('view-autopilot');
  if (!root) return;

  const esc = (t) => String(t ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const STATUS = { review: '待你确认', pending: '已同意·排队中', claimed: '发送中', sent: '已打招呼', partial: '只发了默认招呼语', failed: '失败', skipped: '之前聊过' };
  const REASON = {
    login: '未登录 BOSS', captcha: '触发安全验证', quota: '今日沟通上限', no_button: '页面没有「立即沟通」',
    no_input: '没找到输入框', fill_failed: '话术填写失败', send_not_confirmed: '发送未确认', no_response: '扩展无响应',
  };

  const state = { data: null, filter: 'all', sort: 'time', q: '', open: new Set(), goal: null, offline: false };

  async function call(path, opts) {
    const r = await fetch(path, opts);
    const d = await r.json().catch(() => null);
    if (!r.ok) {
      const e = new Error((d && d.detail) || `HTTP ${r.status}`);
      e.status = r.status;
      throw e;
    }
    return d;
  }
  const put = (path, body) => call(path, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });

  function toast(text, kind = '') {
    const el = document.createElement('div');
    el.className = `apx-toast ${kind}`;
    el.textContent = text;
    $('apx-toasts').appendChild(el);
    setTimeout(() => { el.style.transition = 'opacity .3s'; el.style.opacity = '0'; }, 3800);
    setTimeout(() => el.remove(), 4200);
  }

  function ago(ts) {
    if (!ts) return '';
    const s = (Date.now() - new Date(ts).getTime()) / 1000;
    if (s < 60) return '刚刚';
    if (s < 3600) return `${Math.floor(s / 60)} 分钟前`;
    if (s < 86400) return `${Math.floor(s / 3600)} 小时前`;
    const d = new Date(ts);
    return `${d.getMonth() + 1}/${d.getDate()}`;
  }

  /** 数字从当前值滚到目标值 */
  function countTo(el, to) {
    const from = Number(el.dataset.v || 0);
    el.dataset.v = to;
    if (from === to || matchMedia('(prefers-reduced-motion: reduce)').matches) { el.textContent = to; return; }
    const t0 = performance.now();
    const step = (t) => {
      const p = Math.min(1, (t - t0) / 700);
      el.textContent = Math.round(from + (to - from) * (1 - Math.pow(1 - p, 3)));
      if (p < 1) requestAnimationFrame(step);
    };
    requestAnimationFrame(step);
  }

  function ring(fit) {
    const v = Math.max(0, Math.min(100, Math.round(fit || 0)));
    const C = 2 * Math.PI * 23;
    const cls = v >= 70 ? '' : v >= 50 ? 'mid' : 'low';
    return `<div class="apx-ring ${cls}"><svg viewBox="0 0 54 54"><circle class="bg" cx="27" cy="27" r="23"/><circle class="fg" cx="27" cy="27" r="23" stroke-dasharray="${C}" stroke-dashoffset="${C}" data-off="${C * (1 - v / 100)}"/></svg><b>${v}</b></div>`;
  }

  function animateRings(scope) {
    requestAnimationFrame(() => scope.querySelectorAll('.apx-ring .fg').forEach((c) => { c.style.strokeDashoffset = c.dataset.off; }));
  }

  // ---------- hero ----------
  function renderHero(d) {
    const g = d.goal; const s = d.stats;
    state.goal = g;
    const busy = (s.pending || 0) > 0;
    $('apx-live').className = 'apx-live ' + (g.enabled ? (busy ? 'busy' : 'on') : '');
    $('apx-state').textContent = g.enabled ? `运行中 · 每 ${g.interval_min} 分钟一轮` : '已暂停';

    const ex = d.extension || {};
    $('apx-updated').textContent = (ex.running ? '扩展正在跑 · ' : ex.online ? '扩展在线 · ' : '扩展离线 · ')
      + (ex.version ? `v${ex.version} · ` : '')
      + (d.runs && d.runs[0] ? `上一轮 ${ago(d.runs[0].started_at)}` : '还没跑过');
    if (ex.running) $('apx-live').className = 'apx-live busy';
    const replied = s.replied || 0;
    $('apx-headline').innerHTML = s.sent_total
      ? `已向 <em>${s.sent_total}</em> 个岗位打招呼，<strong>${replied}</strong> 个 HR 回复了你`
        + (s.partial ? ` <span class="apx-sub">（另有 ${s.partial} 个只发了默认招呼语）</span>` : '')
      : g.enabled ? (s.pending ? `已选好 <em>${s.pending}</em> 个岗位，等扩展发出招呼` : '正在替你找合适的岗位') : 'Autopilot 已暂停';
    $('apx-toggle').innerHTML = g.enabled
      ? '<svg viewBox="0 0 24 24"><path d="M8 5v14M16 5v14"/></svg>暂停'
      : '<svg viewBox="0 0 24 24"><path d="M6 4l14 8-14 8z"/></svg>开启';
  }

  function renderMetrics(d) {
    const s = d.stats; const g = d.goal;
    root.querySelectorAll('.apx-metric b[data-k]').forEach((el) => countTo(el, Number(s[el.dataset.k] || 0)));
    const e = d.effective || { daily_greet: g.daily_greet };
    const cap = e.daily_greet;
    const tmp = e.today && e.today.daily_greet ? '·今天' : '';
    $('apx-cap').textContent = e.unlimited ? `今天不设上限` : `上限 ${cap}${tmp}`;
    $('apx-quota-bar').style.width = `${Math.min(100, ((s.sent_today || 0) / Math.max(1, cap)) * 100)}%`;
    $('apx-reply-rate').textContent = s.sent_total ? `回复率 ${Math.round(((s.replied || 0) / s.sent_total) * 100)}%` : '打过招呼后统计';
  }

  // ---------- feed ----------
  function bucket(g) {
    if (g.hr_replies > 0) return 'replied';
    if (g.status === 'claimed') return 'pending';
    return g.status;
  }

  function renderFeed() {
    const items = (state.data && state.data.greets) || [];
    const counts = { all: items.length, replied: 0, sent: 0, review: 0, pending: 0, failed: 0, partial: 0 };
    items.forEach((g) => {
      const b = bucket(g);
      if (b === 'replied') { counts.replied += 1; counts.sent += 1; } else if (counts[b] != null) counts[b] += 1;
    });
    // partial（只发了平台默认招呼语）也计入「已打招呼」，但单独标出数量
    counts.sent += counts.partial;
    Object.entries(counts).forEach(([k, v]) => { const el = $(`f-${k}`); if (el) el.textContent = v; });

    const q = state.q.trim().toLowerCase();
    let list = items.filter((g) => {
      const b = bucket(g);
      if (state.filter === 'sent' && !(b === 'sent' || b === 'replied' || b === 'partial')) return false;
      if (state.filter !== 'all' && state.filter !== 'sent' && b !== state.filter) return false;
      if (q && !`${g.title} ${g.company} ${g.city}`.toLowerCase().includes(q)) return false;
      return true;
    });
    if (state.sort === 'fit') list = [...list].sort((a, b) => (b.fit || 0) - (a.fit || 0));

    const box = $('apx-list');
    if (!items.length) {
      box.innerHTML = `<div class="apx-empty"><img src="https://images.unsplash.com/photo-1634017839464-5c339ebe3cb4?auto=format&fit=crop&w=240&q=70" alt="" onerror="this.remove()"><strong>还没有找到的岗位</strong>点右上角「预览这一轮」看看它会选谁；或者等扩展按时间自动跑（需要 BOSS 保持登录）。</div>`;
      return;
    }
    if (!list.length) { box.innerHTML = '<div class="apx-empty">没有符合筛选条件的岗位</div>'; return; }

    box.innerHTML = list.map((g, i) => {
      const b = bucket(g);
      const label = g.status === 'skipped' && g.error && !/已沟通/.test(g.error) ? '已跳过' : (STATUS[g.status] || g.status);
      const pills = [`<span class="apx-pill ${esc(g.status)}">${esc(label)}</span>`];
      if (g.status === 'skipped' && g.error && !/已沟通/.test(g.error)) pills.push(`<span class="apx-pill">${esc(g.error)}</span>`);
      if (g.status === 'partial') {
        pills.push(`<span class="apx-pill failed">${esc(g.error || '自定义话术未发出')}</span>`);
        pills.push(`<button class="apx-pill" data-retry-partial="${g.id}" style="cursor:pointer">补发自定义话术</button>`);
      }
      if (g.hr_replies) pills.push(`<span class="apx-pill replied">HR 回复 ${g.hr_replies}</span>`);
      if (g.status === 'failed' && g.error) pills.push(`<span class="apx-pill failed">${esc(REASON[g.error] || g.error)}</span>`);
      if (g.salary_raw) pills.push(`<span class="apx-pill">${esc(g.salary_raw)}</span>`);
      return `
      <article class="apx-job apx-in ${state.open.has(g.id) ? 'open' : ''}" data-id="${g.id}" style="--i:${Math.min(i, 12)}">
        ${ring(g.fit)}
        <div class="apx-job-main">
          <div class="apx-job-row"><div class="apx-job-title">${esc(g.title || '未命名岗位')}</div><div class="apx-job-time">${ago(g.done_at || g.created_at)}</div></div>
          <div class="apx-job-meta">${esc(g.company || '公司未标')}${g.city ? ' · ' + esc(g.city) : ''}</div>
          <div class="apx-job-why">${esc(g.reason || '')}</div>
          <div class="apx-pills">${pills.join('')}</div>
          <div class="apx-job-more"><div>
            <div class="apx-msg">${esc(g.message)}</div>
            ${g.hr_last ? `<div class="apx-hrq">${esc(g.hr_last)}</div>` : ''}
            <div class="apx-job-actions">
              <a href="${esc(g.url)}" target="_blank" rel="noopener">打开岗位 ↗</a>
              ${b === 'replied' ? '<a href="https://www.zhipin.com/web/geek/chat" target="_blank" rel="noopener">去回复 HR ↗</a>' : ''}
              <button data-copy="${g.id}">复制话术</button>
            </div>
          </div></div>
        </div>
      </article>`;
    }).join('');
    animateRings(box);
  }

  // ---------- 任务 ----------
  const M_STATUS = { active: '进行中', paused: '已暂停', done: '已完成' };
  function renderMissions(d) {
    const list = d.missions || [];
    $('apx-missions').innerHTML = list.length ? list.map((m, i) => {
      const pct = Math.min(100, Math.round((m.sent / Math.max(1, m.target)) * 100));
      const qpct = Math.min(100 - pct, Math.round((m.queued / Math.max(1, m.target)) * 100));
      return `<div class="apx-mission apx-in ${m.status}" style="--i:${i}">
        <div class="apx-m-top"><b>${esc(m.city)} · ${esc(m.direction)}</b><span class="apx-m-st">${M_STATUS[m.status] || esc(m.status)}</span></div>
        <div class="apx-m-num"><em>${m.sent}</em>/${m.target}<small>已打招呼</small>${m.replied ? `<span class="apx-m-rep">${m.replied} 个 HR 回复</span>` : ''}</div>
        <div class="apx-m-bar"><i style="width:${pct}%"></i><s style="width:${qpct}%"></s></div>
        <div class="apx-m-foot"><span>${esc(m.note || (m.status === 'active' ? '等扩展去 BOSS 搜索…' : ''))}</span>
          <span class="apx-m-act">${m.status === 'active' ? `<button data-m="${m.id}" data-a="pause">暂停</button>` : m.status === 'paused' ? `<button data-m="${m.id}" data-a="resume">继续</button>` : ''}
          ${m.status !== 'done' ? `<button data-m="${m.id}" data-a="cancel">取消</button>` : ''}</span></div>
      </div>`;
    }).join('') : '';
  }

  async function submitMission(text) {
    const btn = $('apx-cmd-go');
    await withBusy(btn, '理解中…', async () => {
      try {
        const r = await call('/api/autopilot/missions', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text }) });
        const parts = (r.missions || []).map((m) => `${m.city}${m.direction} ${m.count} 个`).join('、');
        const fr = r.first_round || {};
        toast(`收到：${parts}。库里先选出 ${fr.queued ?? 0} 个去打招呼，${(r.extension || {}).online ? '扩展马上去 BOSS 找更多' : '扩展上线后会去 BOSS 找更多'}`, 'ok');
        $('apx-cmd-input').value = '';
        load(true);
      } catch (e) { toast(e.status === 404 ? '后端还没重启，任务接口不可用' : '没成功：' + e.message, 'err'); }
    });
  }

  // ---------- HR 请求（需要同意） ----------
  const HR_ICON = { resume: '📄', phone: '📞', wechat: '💬', interview: '📅', reply: '✉️' };
  function renderHr(d) {
    const items = (d.hr_actions || []).filter((a) => a.status === 'review');
    $('apx-hr').hidden = !items.length;
    $('apx-hr-n').textContent = items.length;
    if (!items.length) return;
    const list = $('apx-hr-list');
    if (list.querySelector('textarea:focus')) return;
    list.innerHTML = items.map((a, i) => `
      <div class="apx-rv apx-in" data-hr="${a.id}" data-jobid="${a.job_id || ''}" style="--i:${i}">
        <div class="apx-hr-kind">${HR_ICON[a.kind] || '✉️'}<span>${esc(a.kind_label)}</span></div>
        <div class="apx-rv-main">
          <div class="apx-job-row"><span class="apx-job-title">${esc(a.job_title || 'HR')}</span><span class="apx-job-time">${ago(a.created_at)}</span></div>
          <div class="apx-job-meta">${esc(a.company || '')}${a.city ? ' · ' + esc(a.city) : ''}</div>
          <div class="apx-hrq">${esc(a.hr_text)}</div>
          <textarea class="apx-rv-msg" rows="2" maxlength="300">${esc(a.reply || '')}</textarea>
          <div class="apx-rv-actions">
            <span class="apx-sub">${a.kind === 'resume' ? '同意后：发这句回复 + 点 BOSS 的「发简历」' : a.kind === 'reply' ? '同意后：发送你确认的回复' : '同意后：发这句回复'}</span>
            <button class="apx-btn ghost" data-hract="suggest">AI 建议</button>
            <button class="apx-btn ghost" data-hract="0">不回</button>
            <button class="apx-btn primary" data-hract="1">同意</button>
          </div>
        </div>
      </div>`).join('');
  }

  // ---------- 待你确认 ----------
  let resumeInfo = null;
  function renderReview(d) {
    const items = (d.greets || []).filter((g) => g.status === 'review');
    const box = $('apx-review');
    box.hidden = !items.length;
    $('apx-review-n').textContent = items.length;
    if (!items.length) return;
    if (!resumeInfo) {
      call('/api/autopilot/resume').then((r) => {
        resumeInfo = r;
        if (r.resume_id) { $('apx-resume-link').textContent = `用的简历：${r.file_name} ↗`; $('apx-resume-link').href = r.url; }
      }).catch(() => {});
    }
    const list = $('apx-review-list');
    const editing = list.querySelector('textarea:focus');
    if (editing) return; // 正在改话术时不刷新，免得把输入冲掉
    list.innerHTML = items.map((g, i) => `
      <div class="apx-rv apx-in" data-id="${g.id}" style="--i:${i}">
        ${ring(g.fit)}
        <div class="apx-rv-main">
          <div class="apx-job-row"><a class="apx-job-title" href="${esc(g.url)}" target="_blank" rel="noopener">${esc(g.title || '未命名岗位')} ↗</a><span class="apx-job-time">${ago(g.created_at)}</span></div>
          <div class="apx-job-meta">${esc(g.company || '公司未标')}${g.city ? ' · ' + esc(g.city) : ''}${g.salary_raw ? ' · ' + esc(g.salary_raw) : ''}</div>
          <div class="apx-job-why">${esc(g.reason || '')}</div>
          <textarea class="apx-rv-msg" rows="3" maxlength="300">${esc(g.message)}</textarea>
          <div class="apx-rv-actions">
            <span class="apx-sub apx-rv-count">${(g.message || '').length} 字</span>
            <button class="apx-btn ghost" data-act="skip">跳过</button>
            <button class="apx-btn primary" data-act="approve">同意发送</button>
          </div>
        </div>
      </div>`).join('');
    animateRings(list);
  }

  async function review(ids, action, message) {
    await call('/api/autopilot/greets/review', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ids, action, message }),
    });
  }

  function renderReplies() {
    const items = ((state.data && state.data.greets) || []).filter((g) => g.hr_replies > 0);
    $('apx-replies').innerHTML = items.length
      ? items.slice(0, 8).map((g, i) => `
        <div class="apx-reply apx-in" style="--i:${i}">
          <b>${esc(g.title)}</b><div class="who">${esc(g.company || '')} ${esc(g.city || '')}</div>
          <p>${esc((g.hr_last || '').slice(0, 160))}</p>
        </div>`).join('')
      : '<div class="apx-empty" style="padding:22px 8px">还没有 HR 回复<br>打过招呼的岗位一有回复就会出现在这里</div>';
  }

  function renderFunnel() {
    const runs = (state.data && state.data.runs) || [];
    const last = runs.find((r) => r.status === 'done');
    const box = $('apx-funnel');
    if (!last) { box.innerHTML = '<div class="apx-empty" style="padding:18px 8px">还没有完成的一轮</div>'; }
    else {
      const s = last.summary || {}; const g = s.gated || {};
      const total = (s.candidates || 0) + Object.values(g).reduce((a, b) => a + (b || 0), 0);
      const rows = [
        ['库里岗位', total], ['过硬约束', s.candidates || 0], ['模型判断', s.judged || 0],
        ['达标', s.qualified || 0], ['加入队列', s.queued || 0],
      ];
      const max = Math.max(1, ...rows.map((r) => r[1]));
      box.innerHTML = rows.map(([k, v]) => `<div class="apx-fun-row"><span>${k}</span><div class="apx-fun-bar"><i data-w="${(v / max) * 100}"></i></div><b>${v}</b></div>`).join('')
        + `<div class="apx-sub" style="margin-top:6px">筛掉：否决 ${g.rejected || 0} · 已沟通 ${g.contacted || 0} · 资历不符 ${g.seniority || 0} · 城市 ${g.city || 0} · 非 BOSS ${g.no_url || 0}</div>`;
      requestAnimationFrame(() => box.querySelectorAll('.apx-fun-bar i').forEach((i) => { i.style.width = i.dataset.w + '%'; }));
      $('apx-run-time').textContent = ago(last.started_at);
    }
    $('apx-runs').innerHTML = runs.map((r) => {
      const s = r.summary || {};
      const text = r.status === 'done' ? `+${s.queued || 0} 入队` : (r.status === 'failed' ? '失败' : r.status);
      return `<div class="apx-run ${r.status}"><span>${ago(r.started_at)} · ${esc(r.trigger || '')}</span><b>${esc(text)}</b></div>`;
    }).join('');
  }

  function renderPlan(p) {
    $('apx-plan').innerHTML = `搜 <b>${(p.keywords || []).map(esc).join('、') || '—'}</b> ｜ 城市 <b>${(p.cities || []).map(esc).join('、') || '广州（默认）'}</b> ｜ 今日还能打 <b>${p.greet_remaining_today ?? '-'}</b> 个招呼`;
  }

  function renderOffline(err) {
    state.offline = true;
    $('apx-live').className = 'apx-live';
    $('apx-state').textContent = '后端未加载 Autopilot';
    $('apx-toggle').innerHTML = '<svg viewBox="0 0 24 24"><path d="M6 4l14 8-14 8z"/></svg>开启';
    $('apx-updated').textContent = '每 15 秒自动重试';
    $('apx-headline').textContent = err && err.status === 404 ? '需要重启一次后端' : '连不上后端';
    $('apx-plan').innerHTML = err && err.status === 404
      ? '新功能的接口还没加载：双击项目根目录的 <b>stop.bat</b>，再双击 <b>start.bat</b>，回到这里会自动刷新。'
      : esc(err ? err.message : '');
    $('apx-list').innerHTML = '<div class="apx-skel"></div><div class="apx-skel"></div><div class="apx-skel"></div>';
    $('apx-replies').innerHTML = '';
    $('apx-funnel').innerHTML = '';
    $('apx-runs').innerHTML = '';
  }

  async function load(quiet) {
    try {
      const d = await call('/api/autopilot/dashboard');
      if (state.offline && !quiet) toast('Autopilot 已连接', 'ok');
      state.offline = false;
      state.data = d;
      renderHero(d); renderMetrics(d); renderMissions(d); renderHr(d); renderReview(d); renderFeed(); renderReplies(); renderFunnel();
      window.__apxLast = d;
      window.dispatchEvent(new CustomEvent('apx:data', { detail: d }));
      $('chip-sent').textContent = d.stats.sent_total || 0;
      $('chip-reply').textContent = d.stats.replied || 0;
      $('chip-core').textContent = `${(d.greets || []).length} 个岗位`;
      call('/api/autopilot/plan').then(renderPlan).catch(() => {});
    } catch (e) {
      renderOffline(e);
    }
  }

  // ---------- 设置抽屉 ----------
  const tagFields = {};
  function setupTags() {
    root.querySelectorAll('.apx-tags').forEach((box) => {
      const field = box.dataset.field;
      const input = box.querySelector('input');
      const values = [];
      const draw = () => {
        box.querySelectorAll('.apx-tag').forEach((t) => t.remove());
        values.forEach((v, i) => {
          const t = document.createElement('span');
          t.className = 'apx-tag';
          t.innerHTML = `${esc(v)}<button type="button" aria-label="删除">×</button>`;
          t.querySelector('button').onclick = (ev) => { ev.preventDefault(); values.splice(i, 1); draw(); };
          box.insertBefore(t, input);
        });
      };
      const add = () => {
        String(input.value).split(/[,，、]/).map((x) => x.trim()).filter(Boolean).forEach((x) => { if (!values.includes(x)) values.push(x); });
        input.value = ''; draw();
      };
      input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' || e.key === ',' || e.key === '，') { e.preventDefault(); add(); }
        if (e.key === 'Backspace' && !input.value && values.length) { values.pop(); draw(); }
      });
      input.addEventListener('blur', add);
      box.addEventListener('click', () => input.focus());
      tagFields[field] = { set: (arr) => { values.splice(0, values.length, ...(arr || [])); draw(); }, get: () => [...values] };
    });
  }

  function bindRange(id, out, fmt) {
    const el = $(id);
    const show = () => { $(out).textContent = fmt(el.value); };
    el.addEventListener('input', show);
    return { set: (v) => { el.value = v; show(); }, get: () => Number(el.value) };
  }
  let rDaily; let rFit; let rInt; let rKw; let rPages;

  async function loadToday() {
    try {
      const r = await fetch('/api/autopilot/settings').then((x) => x.json());
      $('apx-today-sum').textContent = r.summary + `，还能发 ${r.remaining_today} 个`;
      const t = r.today && r.today.daily_greet;
      $('t-daily').value = t && t.value >= 0 ? t.value : '';
    } catch (e) { $('apx-today-sum').textContent = '读取失败：' + e.message; }
  }
  async function setToday(changes, msg) {
    try { await put('/api/autopilot/settings', { scope: 'today', changes, note: msg }); toast(msg + '（明天恢复）', 'ok'); loadToday(); load(true); }
    catch (e) { toast('失败：' + e.message, 'err'); }
  }

  let _lastFocus = null;
  function openDrawer() {
    _lastFocus = document.activeElement;
    loadToday();
    const g = state.goal || {};
    Object.entries(tagFields).forEach(([k, f]) => f.set(g[k] || []));
    rDaily.set(g.daily_greet ?? 15); rFit.set(g.min_fit ?? 55); rInt.set(g.interval_min ?? 120);
    $('s-style').value = g.greet_style || '';
    $('s-outsrc').checked = !!g.accept_outsourcing;
    $('s-approval').checked = !!g.require_approval;
    rKw.set(g.max_keywords ?? 8); rPages.set(g.pages_per_keyword ?? 3);
    const drawer = $('apx-drawer');
    drawer.removeAttribute('inert'); drawer.setAttribute('aria-hidden', 'false');
    drawer.classList.add('on'); $('apx-scrim').classList.add('on');
    setTimeout(() => { const first = drawer.querySelector('button, input, select, textarea, a[href]'); first && first.focus(); }, 60);
  }
  function closeAll() {
    const drawer = $('apx-drawer'), modal = $('apx-modal');
    drawer.classList.remove('on'); modal.classList.remove('on'); $('apx-scrim').classList.remove('on');
    drawer.setAttribute('inert', ''); drawer.setAttribute('aria-hidden', 'true');
    modal.setAttribute('inert', ''); modal.setAttribute('aria-hidden', 'true');
    if (_lastFocus && document.contains(_lastFocus)) { try { _lastFocus.focus(); } catch {} }
  }

  async function saveGoal() {
    const body = {
      keywords: tagFields.keywords.get(), cities: tagFields.cities.get(), exclude_title_words: tagFields.exclude_title_words.get(),
      daily_greet: rDaily.get(), min_fit: rFit.get(), interval_min: rInt.get(),
      greet_style: $('s-style').value.trim(), accept_outsourcing: $('s-outsrc').checked,
      require_approval: $('s-approval').checked,
      max_keywords: rKw.get(), pages_per_keyword: rPages.get(),
    };
    try { await put('/api/autopilot/goal', body); toast('目标已保存，下一轮生效', 'ok'); closeAll(); load(true); }
    catch (e) { toast('保存失败：' + e.message, 'err'); }
  }

  // ---------- 动作 ----------
  async function withBusy(btn, label, fn) {
    const html = btn.innerHTML;
    btn.disabled = true; btn.innerHTML = `<span class="spin"></span>${label}`;
    $('apx-live').classList.add('busy');
    try { return await fn(); } finally { btn.disabled = false; btn.innerHTML = html; $('apx-live').classList.remove('busy'); }
  }

  async function preview() {
    await withBusy($('apx-preview'), '判断中…', async () => {
      try {
        const r = await call('/api/autopilot/cycle?trigger=web-preview&dry_run=true', { method: 'POST' });
        const picks = r.preview || []; const skips = r.rejected_by_model || [];
        $('apx-modal-title').textContent = `这一轮会选出 ${picks.length} 个岗位`;
        $('apx-modal-body').innerHTML =
          `<p class="apx-sub">候选 ${r.candidates ?? 0} → 模型判断 ${r.judged ?? 0} → 达标 ${r.qualified ?? 0}（今日额度 ${r.quota ?? 0}）。这只是预览，不会发出任何消息。</p>`
          + (picks.length ? picks.map((p) => `<div class="apx-prev"><b class="score">${Math.round(p.fit)}</b><div><div class="t">${esc(p.title)} <span class="apx-sub">${esc(p.company || '')}</span></div><div class="apx-sub">${esc(p.reason || '')}</div><div class="m">${esc(p.message)}</div></div></div>`).join('')
            : '<div class="apx-empty">这一轮没有达标的岗位</div>')
          + (skips.length ? `<h3 style="color:var(--a-t1);font-size:14px;margin:18px 0 4px">模型判为不合适的</h3>` + skips.map((s) => `<div class="apx-prev skip"><b class="score">${Math.round(s.fit)}</b><div><div class="t">${esc(s.title)}</div><div class="apx-sub">${esc(s.reason || '')}${s.seniority_mismatch ? ' · 资历不符' : ''}</div></div></div>`).join('') : '')
          + `<div style="margin-top:16px;display:flex;gap:8px"><button class="apx-btn primary" id="apx-confirm-run">没问题，加入队列</button></div>`;
        const md = $('apx-modal'); md.removeAttribute('inert'); md.setAttribute('aria-hidden', 'false');
        md.classList.add('on'); $('apx-scrim').classList.add('on');
        $('apx-confirm-run').onclick = async () => { closeAll(); try { await call('/api/autopilot/cycle?trigger=web', { method: 'POST' }); } catch {} runReal(); };
      } catch (e) { toast(e.status === 404 ? '后端还没重启，Autopilot 接口不可用' : '预览失败：' + e.message, 'err'); }
    });
  }

  async function runReal() {
    await withBusy($('apx-run'), '已通知扩展…', async () => {
      try {
        const r = await call('/api/autopilot/run-now', { method: 'POST' });
        const ex = r.extension || {};
        toast(ex.online
          ? '已通知浏览器扩展，1 分钟内开始：搜索 → 补全 → 判断 → 打招呼 → 同步回复'
          : '已记下请求。扩展暂时不在线（Edge 没开或扩展没加载 0.18.0），它一上线就会开始跑', ex.online ? 'ok' : 'err');
        load(true);
      } catch (e) { toast(e.status === 404 ? '后端还没重启，新接口不可用' : '失败：' + e.message, 'err'); }
    });
  }

  async function toggle() {
    try {
      const g = await put('/api/autopilot/goal', { enabled: !(state.goal && state.goal.enabled) });
      toast(g.enabled ? 'Autopilot 已开启' : 'Autopilot 已暂停', 'ok');
      load(true);
    } catch (e) { toast('切换失败：' + e.message, 'err'); }
  }

  function wireToday() {
    $('t-set').onclick = () => { const v = parseInt($('t-daily').value, 10); if (isNaN(v)) return toast('先填数字', 'err'); setToday({ daily_greet: v }, `今天上限 ${v}`); };
    $('t-unlimited').onclick = () => setToday({ daily_greet: -1 }, '今天不设上限');
    $('t-pause').onclick = () => setToday({ enabled: false }, '今天暂停');
    $('t-clear').onclick = async () => { await fetch('/api/autopilot/settings/today', { method: 'DELETE' }); toast('已恢复长期设置', 'ok'); loadToday(); load(true); };
  }

  window.apxReload = () => load(true);
  function wire() {
    try { wireToday(); } catch (e) { console.warn(e); }
    // portal overlays：抽屉/弹窗/遮罩/提示挂到 body 下，不受视图容器的 transform / overflow 影响
    ['apx-scrim', 'apx-drawer', 'apx-modal', 'apx-toasts'].forEach((id) => { const n = $(id); if (n && n.parentElement !== document.body) document.body.appendChild(n); });
    const _dr = $('apx-drawer'), _md = $('apx-modal');
    if (_dr) { _dr.setAttribute('inert', ''); _dr.setAttribute('aria-hidden', 'true'); }
    if (_md) { _md.setAttribute('inert', ''); _md.setAttribute('aria-hidden', 'true'); }
    setupTags();
    rDaily = bindRange('s-daily', 'v-daily', (v) => `${v} 个/天`);
    rFit = bindRange('s-minfit', 'v-minfit', (v) => `${v} 分`);
    rKw = bindRange('s-kw', 'v-kw', (v) => `${v} 个`);
    rPages = bindRange('s-pages', 'v-pages', (v) => `${v} 页`);
    rInt = bindRange('s-interval', 'v-interval', (v) => (v >= 60 ? `${(v / 60).toFixed(v % 60 ? 1 : 0)} 小时` : `${v} 分钟`));

    $('apx-preview').onclick = preview;
    $('apx-run').onclick = runReal;
    $('apx-toggle').onclick = toggle;
    $('apx-open-settings').onclick = openDrawer;
    $('apx-close-settings').onclick = closeAll;
    $('apx-modal-close').onclick = closeAll;
    $('apx-scrim').onclick = closeAll;
    $('apx-save').onclick = saveGoal;
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') closeAll(); });

    $('apx-filters').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-f]'); if (!b) return;
      state.filter = b.dataset.f;
      $('apx-filters').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
      renderFeed();
    });
    $('apx-sort').addEventListener('click', (e) => {
      const b = e.target.closest('button[data-s]'); if (!b) return;
      state.sort = b.dataset.s;
      $('apx-sort').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x === b));
      renderFeed();
    });
    let qt; $('apx-q').addEventListener('input', (e) => { clearTimeout(qt); qt = setTimeout(() => { state.q = e.target.value; renderFeed(); }, 120); });

    $('apx-list').addEventListener('click', async (e) => {
      const retry = e.target.closest('[data-retry-partial]');
      if (retry) {
        e.stopPropagation();
        retry.disabled = true;
        try {
          const r = await call('/api/autopilot/greets/retry-partial', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ ids: [Number(retry.dataset.retryPartial)] }),
          });
          toast(r.updated ? '已放回队列，下一轮补发自定义话术' : '没有可补发的记录', r.updated ? 'ok' : 'err');
          load(true);
        } catch (err) { toast('操作失败：' + err.message, 'err'); retry.disabled = false; }
        return;
      }
      const copy = e.target.closest('[data-copy]');
      if (copy) {
        e.stopPropagation();
        const g = (state.data.greets || []).find((x) => String(x.id) === copy.dataset.copy);
        try { await navigator.clipboard.writeText(g.message); toast('话术已复制', 'ok'); } catch { toast('复制失败', 'err'); }
        return;
      }
      if (e.target.closest('a')) return;
      const card = e.target.closest('.apx-job'); if (!card) return;
      const id = Number(card.dataset.id);
      if (state.open.has(id)) state.open.delete(id); else state.open.add(id);
      card.classList.toggle('open');
    });

    $('apx-cmd-form').addEventListener('submit', (e) => { e.preventDefault(); const t = $('apx-cmd-input').value.trim(); if (t) submitMission(t); });
    root.querySelectorAll('.apx-cmd-hints [data-say]').forEach((b) => b.addEventListener('click', () => { $('apx-cmd-input').value = b.dataset.say; $('apx-cmd-input').focus(); }));
    $('apx-missions').addEventListener('click', async (e) => {
      const b = e.target.closest('button[data-m]'); if (!b) return;
      if (b.dataset.a === 'cancel' && !confirm('取消这个任务？已经打过的招呼不受影响')) return;
      try { await call(`/api/autopilot/missions/${b.dataset.m}/${b.dataset.a}`, { method: 'POST' }); load(true); } catch (err) { toast('操作失败：' + err.message, 'err'); }
    });

    $('apx-hr-list').addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-hract]'); if (!btn) return;
      const card = btn.closest('[data-hr]');
      if (btn.dataset.hract === 'suggest') {
        const ta = card.querySelector('textarea');
        try {
          const r = await call('/api/reply/suggest', { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ messages: [{ role: 'HR', text: card.querySelector('.apx-hrq')?.textContent || '' }],
              job_id: Number(card.dataset.jobid) || null, job_title: card.querySelector('.apx-job-title')?.textContent || '' }) });
          const cs = r.candidates || [];
          if (!cs.length) { toast('没有生成建议', 'err'); return; }
          const i = Number(card.dataset.ci || 0) % cs.length; card.dataset.ci = String(i + 1);
          ta.value = cs[i].text || ''; ta.focus(); toast('已填入建议，可再点切换', 'ok');
        } catch (err) { toast('生成建议失败：' + err.message, 'err'); }
        return;
      }
      btn.disabled = true;
      try {
        await call(`/api/autopilot/hr-actions/${card.dataset.hr}/decide`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ approve: btn.dataset.hract === '1', reply: card.querySelector('textarea').value }),
        });
        card.style.transition = 'opacity .3s, transform .3s'; card.style.opacity = '0'; card.style.transform = 'translateX(24px)';
        toast(btn.dataset.hract === '1' ? '已同意，扩展下一轮会回复' : '已忽略', 'ok');
        setTimeout(() => load(true), 320);
      } catch (err) { toast('操作失败：' + err.message, 'err'); btn.disabled = false; }
    });

    $('apx-review-list').addEventListener('input', (e) => {
      if (!e.target.matches('.apx-rv-msg')) return;
      e.target.closest('.apx-rv').querySelector('.apx-rv-count').textContent = `${e.target.value.trim().length} 字`;
    });
    $('apx-review-list').addEventListener('click', async (e) => {
      const btn = e.target.closest('button[data-act]'); if (!btn) return;
      const card = btn.closest('.apx-rv'); const id = Number(card.dataset.id);
      const msg = card.querySelector('.apx-rv-msg').value.trim();
      btn.disabled = true;
      try {
        await review([id], btn.dataset.act, btn.dataset.act === 'approve' ? msg : undefined);
        card.style.transition = 'opacity .3s, transform .3s'; card.style.opacity = '0'; card.style.transform = 'translateX(24px)';
        toast(btn.dataset.act === 'approve' ? '已同意，扩展下一轮会发出' : '已跳过', 'ok');
        setTimeout(() => load(true), 320);
      } catch (err) { toast('操作失败：' + err.message, 'err'); btn.disabled = false; }
    });
    $('apx-approve-all').onclick = async () => {
      const cards = [...$('apx-review-list').querySelectorAll('.apx-rv')];
      try {
        for (const c of cards) await review([Number(c.dataset.id)], 'approve', c.querySelector('.apx-rv-msg').value.trim());
        toast(`已同意 ${cards.length} 个，扩展下一轮会发出`, 'ok'); load(true);
      } catch (err) { toast('操作失败：' + err.message, 'err'); }
    };
    $('apx-skip-all').onclick = async () => {
      const ids = [...$('apx-review-list').querySelectorAll('.apx-rv')].map((c) => Number(c.dataset.id));
      if (!ids.length || !confirm(`跳过全部 ${ids.length} 个？`)) return;
      try { await review(ids, 'skip'); toast('已全部跳过', 'ok'); load(true); } catch (err) { toast('操作失败：' + err.message, 'err'); }
    };

    // 卡片 3D 倾斜 + 跟随光斑
    const list = $('apx-list');
    list.addEventListener('pointermove', (e) => {
      const card = e.target.closest('.apx-job'); if (!card || matchMedia('(prefers-reduced-motion: reduce)').matches) return;
      const r = card.getBoundingClientRect();
      const x = (e.clientX - r.left) / r.width; const y = (e.clientY - r.top) / r.height;
      card.style.setProperty('--mx', `${x * 100}%`); card.style.setProperty('--my', `${y * 100}%`);
      card.style.transform = `rotateX(${(0.5 - y) * 4}deg) rotateY(${(x - 0.5) * 5}deg) translateZ(0)`;
    });
    list.addEventListener('pointerout', (e) => {
      const card = e.target.closest('.apx-job'); if (card && !card.contains(e.relatedTarget)) card.style.transform = '';
    });
    // 3D 星系里点光点 → 滚到对应卡片并展开
    window.addEventListener('apx:focus', (e) => {
      const id = Number(e.detail);
      state.filter = 'all'; state.q = ''; $('apx-q').value = '';
      $('apx-filters').querySelectorAll('button').forEach((x) => x.classList.toggle('on', x.dataset.f === 'all'));
      state.open.add(id); renderFeed();
      const card = list.querySelector(`.apx-job[data-id="${id}"]`);
      if (card) { card.scrollIntoView({ behavior: 'smooth', block: 'center' }); card.animate([{ boxShadow: '0 0 0 3px rgba(91,91,214,.5)' }, { boxShadow: '0 0 0 0 rgba(91,91,214,0)' }], { duration: 1200 }); }
    });

    const isActive = () => root.classList.contains('active');
    document.querySelectorAll('.tab[data-view="autopilot"]').forEach((t) => t.addEventListener('click', () => load()));
    window.addEventListener('hashchange', () => { if (location.hash === '#autopilot') load(); });
    if (location.hash === '#autopilot') load();
    // 看板开着时定时刷新；后端离线时也会持续探测，重启完成后自动恢复
    setInterval(() => { if (isActive() && !document.hidden) load(true); }, 15000);
  }

  wire();
})();
