/* 面试准备与复盘页面 */
(function () {
  const $ = (s, r = document) => r.querySelector(s);
  const esc = (s) => String(s ?? '').replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const api = async (u, o) => {
    const r = await fetch(u, o);
    if (!r.ok) throw new Error((await r.text()).slice(0, 160) || `HTTP ${r.status}`);
    return r.json();
  };
  let inited = false;

  function fillSelect(sel, items, label, placeholder) {
    if (!sel) return;
    const cur = sel.value;
    sel.innerHTML = `<option value="">${placeholder}</option>` + items.map((x) =>
      `<option value="${x.id}">${esc(x.file_name || x.title || ('#' + x.id))}</option>`).join('');
    if (cur && [...sel.options].some((o) => o.value === cur)) sel.value = cur;
  }

  async function initOptions() {
    try {
      const rs = await api('/api/resumes');
      fillSelect($('#iv-resume'), (rs.items || []).filter((x) => x.parse_status === 'done'), 'file_name', '先上传并解析简历');
      const def = (rs.items || []).find((x) => x.is_default);
      if (def && $('#iv-resume') && !$('#iv-resume').value) $('#iv-resume').value = String(def.id);
    } catch (e) { /* ignore */ }
    try {
      const jobs = await api('/api/jobs?limit=1000');
      fillSelect($('#iv-job'), jobs.items || [], 'title', '选择目标岗位');
    } catch (e) { /* ignore */ }
  }

  function renderPrep(d) {
    const c = d.content || {};
    const qs = (c.questions || []).map((q, i) => `
      <div class="panel" style="margin:10px 0">
        <b>${i + 1}. ${esc(q.question || q.q || '')}</b>
        <div class="hint" style="margin-top:4px">${esc(q.type || '问题')} · 简历依据：${esc(q.evidence || '未体现')}${q.gap ? ' · 需准备：' + esc(q.gap) : ''}</div>
      </div>`).join('');
    $('#iv-prep').innerHTML = `
      <p class="status">${esc(c.summary || d.title || '')}（来源：${d.source === 'llm' ? '模型生成' : '规则兜底'}）</p>
      ${qs || '<div class="empty">没有生成题目</div>'}
      <div class="two">
        <div class="panel"><h4>简历证据</h4><ul class="clean">${(c.evidence || []).map((x) => `<li>${esc(x)}</li>`).join('') || '<li>暂无</li>'}</ul></div>
        <div class="panel"><h4>缺口 / 准备点</h4><ul class="clean">${(c.gaps || []).map((x) => `<li>${esc(x)}</li>`).join('') || '<li>暂无</li>'}</ul></div>
      </div>
      <div class="panel"><h4>可以反问面试官</h4><ul class="clean">${(c.ask_back || []).map((x) => `<li>${esc(x)}</li>`).join('') || '<li>暂无</li>'}</ul></div>`;
  }

  async function loadCachedPrep() {
    const rid = $('#iv-resume')?.value, jid = $('#iv-job')?.value;
    if (!rid || !jid) return;
    try {
      const d = await api(`/api/interview/prep?resume_id=${encodeURIComponent(rid)}&job_id=${encodeURIComponent(jid)}`);
      if (d.exists) renderPrep(d);
      else $('#iv-prep').innerHTML = '<div class="empty">还没有这个岗位的面试准备，点「生成面试准备」。</div>';
    } catch (e) { /* ignore */ }
  }

  async function renderReviews() {
    try {
      const d = await api('/api/interview/reviews?limit=10');
      $('#iv-reviews').innerHTML = (d.items || []).map((x) => {
        const s = x.summary || {};
        return `<div class="panel" style="margin:10px 0"><b>${esc(x.job_title || '面试复盘')}</b>
          <p>${esc(s.summary || '')}</p>
          <div class="hint">做得好：${esc((s.went_well || []).join('；') || '—')}<br>待改进：${esc((s.improve || []).join('；') || '—')}<br>下一步：${esc((s.next_actions || []).join('；') || '—')}</div></div>`;
      }).join('') || '<div class="empty">还没有复盘记录。</div>';
    } catch (e) { /* ignore */ }
  }

  async function prep() {
    const rid = Number($('#iv-resume')?.value || 0), jid = Number($('#iv-job')?.value || 0);
    if (!rid || !jid) { $('#iv-status').textContent = '请先选择简历和岗位'; return; }
    const btn = $('#iv-prep-btn'); btn.disabled = true; btn.textContent = '准备中…';
    $('#iv-status').textContent = '读取岗位与简历，生成面试清单中…';
    try {
      const d = await api('/api/interview/prep', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resume_id: rid, job_id: jid, use_llm: true }) });
      renderPrep(d); $('#iv-status').textContent = '已生成（同一岗位会缓存，可随时再看）';
    } catch (e) { $('#iv-status').textContent = '失败：' + e.message; }
    finally { btn.disabled = false; btn.textContent = '生成面试准备'; }
  }

  async function review() {
    const notes = ($('#iv-notes')?.value || '').trim();
    if (!notes) { $('#iv-status').textContent = '先写几句面试记录'; return; }
    const jid = Number($('#iv-job')?.value || 0) || null;
    const title = $('#iv-job')?.selectedOptions?.[0]?.textContent || '';
    const btn = $('#iv-review-btn'); btn.disabled = true; btn.textContent = '整理中…';
    try {
      await api('/api/interview/review', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ job_id: jid, job_title: title, notes, use_llm: true }) });
      $('#iv-notes').value = ''; await renderReviews();
    } catch (e) { $('#iv-status').textContent = '失败：' + e.message; }
    finally { btn.disabled = false; btn.textContent = '整理复盘'; }
  }

  window.loadInterview = async function () {
    if (!inited) {
      inited = true;
      $('#iv-prep-btn')?.addEventListener('click', prep);
      $('#iv-review-btn')?.addEventListener('click', review);
      $('#iv-job')?.addEventListener('change', loadCachedPrep);
      $('#iv-resume')?.addEventListener('change', loadCachedPrep);
    }
    await initOptions();
    await loadCachedPrep();
    await renderReviews();
  };
  if (location.hash === '#interview') document.addEventListener('DOMContentLoaded', () => setTimeout(() => window.loadInterview && window.loadInterview(), 200));
})();
