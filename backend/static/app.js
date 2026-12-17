/**
 * 小新求职前端。
 *
 * 刻意保持无框架：只有四个视图、一次请求对应一次渲染，没有需要跨组件共享的复杂状态。
 * 引入构建工具与状态库会让「改一行看效果」多出编译等待，对单用户本地工具是负收益。
 */

// 换行符常量。为什么不用反斜杠-n 字面量：
// 这个项目的 JS 有一部分是通过 Python 脚本注入的（scripts/inject_*.py），
// 而 bash heredoc 会把那个转义序列解释成真实换行，导致字符串断裂。
// 用常量避免这个坑，也让「要换行」这件事在代码里显式可见。
const NL = String.fromCharCode(10);

const state = {
  resumes: [],
  jobs: [],
  jobSource: '',      // '' = 全部平台；否则按 source 过滤
  jobSources: {},     // { boss: 12, liepin: 3, ... }

  // 最近一次匹配结果，供"岗位对比"取字段用。
  // 不重新请求接口：对比必须和当前列表看到的是同一批数据，否则数字对不上
  matches: null,
  // 勾选待对比的岗位 id。用 Set 而不是数组，避免重复添加
  compare: new Set(),

  pollTimer: null,
  // job_id -> { score, decision, detail_level }。为空表示没选简历、按时间排序
  jobScores: {},
};

/* ---------- 基础设施 ---------- */

async function api(path, options = {}) {
  const resp = await fetch(path, options);
  const raw = await resp.text();
  let data = null;
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch {
      data = null;
    }
  }
  if (!resp.ok) {
    // FastAPI 的 detail 可能是字符串，也可能是校验错误数组
    let msg = `HTTP ${resp.status}`;
    if (data && data.detail !== undefined) {
      msg = typeof data.detail === 'string' ? data.detail : JSON.stringify(data.detail);
    } else if (raw) {
      msg = raw.slice(0, 200);
    }
    // 上游临时故障（模型端点连不上）现在后端返回 503 + retryable。
    // 把可重试标记挂到 error 上，调用方才能显示「重试」按钮而不是只报错。
    const err = new Error(msg);
    err.retryable = resp.status === 503 || (data && data.retryable === true);
    err.status = resp.status;
    throw err;
  }
  return data;
}

function esc(text) {
  return String(text ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  }[c]));
}

let toastTimer = null;
function toast(message, isError = false) {
  const node = document.getElementById('toast');
  node.textContent = message;
  node.className = 'toast show' + (isError ? ' error' : '');
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.className = 'toast'; }, 3200);
}

function setStatus(id, text, kind = '') {
  const node = document.getElementById(id);
  node.textContent = text || '';
  node.className = 'status' + (kind ? ' ' + kind : '');
}

/**
 * 骨架屏：数据在路上时先给形状，比「加载中…」一行灰字更有反馈感。
 *
 * 为什么只在首次加载用
 *   刷新（比如重解析后重拉）如果也闪骨架屏，页面会一直抖。
 *   已经有数据时应该保持旧内容，静默替换 —— 这是列表刷新和首次加载的区别。
 */
function showSkeleton(box, rows = 3) {
  if (!box) return;
  box.innerHTML = Array.from({ length: rows })
    .map(() => '<div class="skeleton skeleton-row"></div>')
    .join('');
}

/** 按钮执行期间禁用并改文案，避免长任务被重复点击 */
async function withLoading(btn, label, fn) {
  const original = btn.textContent;
  btn.disabled = true;
  btn.textContent = label;
  // 转圈动画靠这个 class（见 style.css 的 button.is-loading）：
  // 纯文字「匹配中…」在按钮里不构成"还在动"的信号
  btn.classList.add('is-loading');
  try {
    return await fn();
  } finally {
    btn.disabled = false;
    btn.textContent = original;
    btn.classList.remove('is-loading');
  }
}

/* ---------- 视图切换 ---------- */

// 视图白名单。新增标签页时必须同步加进来，否则 activateView 会静默返回，
// 点 tab 没反应、hash 也恢复不了 —— 加「工作台」时就漏了，查了两轮才定位
const VIEWS = ['autopilot', 'home', 'resumes', 'jobs', 'radar', 'match', 'workbench', 'review', 'interview', 'chat'];

/**
 * 给列表项注入错峰序号，配合 CSS 的 animation-delay 做入场动画。
 *
 * 为什么用 JS 注入 --i 而不是 CSS nth-child
 *   列表长度是动态的（简历 8 份、岗位 116 个）。CSS 只能硬编码前 N 项，
 *   第 N+1 项突然没动画会显得很突兀。而且重渲染之后序号要重算，
 *   CSS 做不到"每次渲染都从头开始错峰"。
 *
 * 只对屏幕内可见的项做动画：116 个岗位全部参与动画会让主线程卡一下，
 * 而且用户也看不到下面那些。
 */
function staggerList(container, selector = '.item', limit = 14) {
  if (!container) return;
  const items = container.querySelectorAll(selector);
  items.forEach((el, i) => {
    if (i < limit) {
      el.style.setProperty('--i', String(i));
      // 重设动画：同一次渲染内元素是新插入的，但如果是"复用已有 DOM 更新内容"
      // 就要显式重置，否则动画只在第一次播
      el.style.animation = 'none';
      void el.offsetWidth;  // 强制 reflow，让上面的 none 生效
      el.style.animation = '';
    } else {
      el.style.setProperty('--i', '0');
    }
  });
}

/**
 * 滚动揭示：卡片进入视口时淡入上浮。
 *
 * 用 IntersectionObserver 而不是监听 scroll：
 *   scroll 事件每帧都触发，要在回调里做 getBoundingClientRect（强制同步布局），
 *   长列表下会明显掉帧。IO 是浏览器内部算好的，回调只在真正进入/离开时跑。
 */
let revealObserver = null;
function observeReveal(root = document) {
  if (!('IntersectionObserver' in window)) return;
  if (!revealObserver) {
    revealObserver = new IntersectionObserver((entries) => {
      entries.forEach((entry) => {
        if (!entry.isIntersecting) return;
        entry.target.classList.add('reveal-in');
        revealObserver.unobserve(entry.target);  // 只播一次
      });
    }, { rootMargin: '0px 0px -8% 0px', threshold: 0.04 });
  }
  root.querySelectorAll('.panel:not(.reveal):not(.reveal-in)').forEach((el) => {
    el.classList.add('reveal');
    revealObserver.observe(el);
  });
}

/**
 * 匹配页的两个复选框从求职偏好初始化，不硬编码。
 *
 * 为什么（2026-12-14 实测）
 *   HTML 里「接受外包」默认勾选、「接受实习」默认不勾。
 *   但本项目的用户是实习阶段 —— 首次进匹配页就看不到实习岗，
 *   而雷达页却把他当实习阶段判（达标 14 个）。两个页面又对不上。
 *   现在以偏好为准，用户手动改过就不再覆盖（见 matchTouched）。
 */
let matchPrefsApplied = false;
async function applyMatchPrefs() {
  if (matchPrefsApplied) return;
  try {
    const radar = await api('/api/radar?limit=1');
    const pref = radar?.pref || {};
    const intern = document.getElementById('match-internship');
    const outsource = document.getElementById('match-outsourcing');
    const cities = document.getElementById('match-cities');
    // stage 缺省按 internship —— 与本项目主要用户一致，也与雷达同源
    const stage = pref.stage || 'internship';
    if (intern && !intern.dataset.touched) intern.checked = stage !== 'campus';
    if (outsource && !outsource.dataset.touched) outsource.checked = pref.accept_outsourcing !== false;
    if (cities && !cities.value && (pref.cities || []).length && !cities.dataset.touched) {
      cities.value = pref.cities.join(',');
    }
    matchPrefsApplied = true;
  } catch {
    // 偏好读不到就用 HTML 默认值，不该挡住匹配本身
  }
}

function activateView(name) {
  if (!VIEWS.includes(name)) return;
  document.querySelectorAll('.tab').forEach((t) => {
    t.classList.toggle('active', t.dataset.view === name);
  });
  document.querySelectorAll('.view').forEach((v) => {
    v.classList.toggle('active', v.id === 'view-' + name);
  });
  // 切到新视图后，把该视图里的卡片重新纳入观察（新视图的卡片之前是 display:none，
  // IO 对隐藏元素不会触发回调）
  const view = document.getElementById('view-' + name);
  if (view) observeReveal(view);
  if (name === 'match') applyMatchPrefs();
}

/**
 * 进入「发现」页要拉的三份数据。
 *
 * 抽成函数而不是两处各写一遍：这个页面有两条进入路径（点击侧栏、刷新时按 hash
 * 恢复），之前两条各写各的，加「投递之后」面板时只改了其中一条，
 * 刷新进来就是空白 —— 而且不报错，看起来像后端没数据。
 */
function enterRadar() {
  loadRadar();
  loadRadarPlan();
  loadAfterPanel();
  loadDiscover();
  loadTasks();
}

document.querySelectorAll('.tab').forEach((tab) => {
  tab.addEventListener('click', () => {
    activateView(tab.dataset.view);
    // 用 hash 记住当前位置：刷新后不会跳回第一个标签
    history.replaceState(null, '', `#${tab.dataset.view}`);
    if (tab.dataset.view === 'workbench') {
      fillWorkbenchSelects();
      loadWorkbenchStats();
    }
    if (tab.dataset.view === 'home') loadHome();
    if (tab.dataset.view === 'radar') enterRadar();
    if (tab.dataset.view === 'review') loadGapPriority();
    if (tab.dataset.view === 'interview' && window.loadInterview) window.loadInterview();
  });
});

// 工作台入口：岗位列表和匹配卡片上的「工作台」按钮都走这里
document.addEventListener('click', (ev) => {
  const btn = ev.target.closest('[data-workbench]');
  if (!btn) return;
  const jobId = Number(btn.dataset.workbench) || 0;
  if (!jobId) return;
  fillWorkbenchSelects();
  document.getElementById('wb-job').value = String(jobId);
  activateView('workbench');
  history.replaceState(null, '', '#workbench');
  loadWorkbench(jobId);
});

// hash 视图恢复放到数据就绪之后：数据没到就切视图，工作台/建议页会是空壳

/* ---------- 概览 ---------- */

/**
 * 概览页：把散落在各页的关键数据集中成一份「当前状态」。
 *
 * 为什么需要（这是「页面很普通」的根因）
 *   后端有 15+ 个接口前端从没调过：记忆总览、分数校准、该跟进、
 *   搜索计划概览……用户要判断「我现在该做什么」，得在 7 个页面之间翻。
 *   这一页只回答三个问题：我现在什么状态 / 该做什么 / 系统有多了解我。
 *
 * 四个请求用 allSettled 并行发：任何一路失败都不影响其他块渲染。
 * 校准接口在零投递时返回空桶，不该让整页卡在加载中。
 */
async function loadHome() {
  const metrics = document.getElementById('home-metrics');
  if (!metrics) return;

  const [statsR, radarR, memR, calibR] = await Promise.allSettled([
    api('/api/applications/stats'),
    api('/api/radar?limit=1'),
    api('/api/memory/overview'),
    api('/api/applications/calibration'),
  ]);

  const stats = statsR.status === 'fulfilled' ? statsR.value : null;
  const radar = radarR.status === 'fulfilled' ? radarR.value : null;
  const mem = memR.status === 'fulfilled' ? memR.value : null;
  const calib = calibR.status === 'fulfilled' ? calibR.value : null;

  renderHomeMetrics(metrics, { stats, radar, mem });
  renderHomeNext({ stats, radar, mem, calib });
  renderHomeFollowups();
  renderHomeMemory(mem);
  renderHomeCalib(calib);
}

/** 顶部四个指标：岗位池 / 可达 / 已投 / 记忆 */
function renderHomeMetrics(box, { stats, radar, mem }) {
  const reachable = (radar && radar.grade_counts && radar.grade_counts.reachable) || 0;
  const total = (radar && radar.total_jobs) || 0;
  const applied = (stats && stats.applied) || 0;
  const replied = (stats && stats.replied) || 0;
  const episodes = (mem && mem.episode_total) || 0;

  const cells = [
    { v: total, t: '在库岗位', d: '全库扫描数', cls: '' },
    { v: reachable, t: '可达岗位', d: '通过硬约束', cls: reachable ? 'ok' : '' },
    { v: applied, t: '已投', d: replied ? replied + ' 个有回应' : '还没有回应', cls: applied ? 'info' : '' },
    { v: episodes, t: '情节记忆', d: '跨会话摘要', cls: '' },
  ];

  box.innerHTML = cells
    .map(function (c) {
      return (
        '<div class="home-metric ' + c.cls + '">' +
        '<div class="v">' + c.v + '</div>' +
        '<div class="t">' + esc(c.t) + '</div>' +
        '<div class="d">' + esc(c.d) + '</div>' +
        '</div>'
      );
    })
    .join('');
}

/** 下一步：按当前状态给最该做的事，优先级从高到低 */
function renderHomeNext(state) {
  var box = document.getElementById('home-next-box');
  if (!box) return;
  var stats = state.stats, radar = state.radar, mem = state.mem, calib = state.calib;

  var reachable = (radar && radar.grade_counts && radar.grade_counts.reachable) || 0;
  var applied = (stats && stats.applied) || 0;
  var replied = (stats && stats.replied) || 0;
  var episodes = (mem && mem.episode_total) || 0;
  var profileCount = (mem && mem.profile_count) || 0;

  var tips = [];

  if (!profileCount) {
    tips.push({
      idx: '1', title: '先上传一份简历',
      desc: '没有简历就没有画像，匹配、定制、建议都跑不起来。',
      label: '去简历页', view: 'resumes',
    });
  } else if (!reachable) {
    tips.push({
      idx: '1', title: '还没有可达岗位',
      desc: '库里 0 个岗位通过硬约束。去「发现」页跑一轮官网抓取，或放宽城市/性质设置。',
      label: '去发现页', view: 'radar',
    });
  } else if (!applied) {
    tips.push({
      idx: '1', title: '有 ' + reachable + ' 个岗位能投，但还没开始投',
      desc: '先挑 3-5 个最匹配的投出去。投递记录本身也是校准数据。',
      label: '去匹配页', view: 'match',
    });
  } else if (!replied) {
    tips.push({
      idx: '1', title: '已投 ' + applied + ' 家，还没有回应',
      desc: '可以先扩大基数——还有 ' + reachable + ' 个可达岗位没投。',
      label: '去匹配页', view: 'match',
    });
  } else {
    tips.push({
      idx: '1', title: '优先跟进有回应的 ' + replied + ' 家',
      desc: '已投 ' + applied + ' 家、' + replied + ' 个有回应。跟进比继续投更有价值。',
      label: '看该跟进', anchor: 'home-followups',
    });
  }

  if (episodes < 3) {
    tips.push({
      idx: '2', title: '多聊几轮，记忆才准',
      desc: '目前只有 ' + episodes + ' 条情节记忆。聊得越多，「它记得你」越明显。',
      label: '去对话', view: 'chat',
    });
  }

  var calibEmpty = !calib || (calib.buckets || []).every(function (b) { return !b.enough; });
  if (calibEmpty) {
    tips.push({
      idx: '3', title: '分数还没有校准数据',
      desc: '投够 20-30 家后，这里会显示「哪个分数段真的有回应」，以及要不要调阈值。',
      label: '', view: '',
    });
  }

  box.innerHTML = tips
    .map(function (t) {
      var btn = '';
      if (t.view) {
        btn = '<button class="small" data-goto="' + t.view + '">' + esc(t.label) + '</button>';
      } else if (t.anchor) {
        btn = '<button class="small" data-anchor="' + t.anchor + '">' + esc(t.label) + '</button>';
      }
      return (
        '<div class="next-item">' +
        '<span class="next-idx">' + t.idx + '</span>' +
        '<div class="next-body">' +
        '<div class="next-title">' + esc(t.title) + '</div>' +
        '<div class="next-desc">' + esc(t.desc) + '</div>' +
        '</div>' + btn + '</div>'
      );
    })
    .join('');

  box.querySelectorAll('[data-goto]').forEach(function (b) {
    b.addEventListener('click', function () {
      var v = b.dataset.goto;
      activateView(v);
      history.replaceState(null, '', '#' + v);
      if (v === 'radar') enterRadar();
      if (v === 'review') loadGapPriority();
      if (v === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }
    });
  });
  box.querySelectorAll('[data-anchor]').forEach(function (b) {
    b.addEventListener('click', function () {
      var el = document.getElementById(b.dataset.anchor);
      if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
    });
  });
}

/** 该跟进：超期未回应的投递 */
async function renderHomeFollowups() {
  var box = document.getElementById('home-followups-box');
  var count = document.getElementById('home-followups-count');
  if (!box) return;
  try {
    var d = await api('/api/applications/followups');
    if (count) count.textContent = d.count ? d.count + ' 个' : '';
    if (!d.items || !d.items.length) {
      box.innerHTML = '<div class="empty">暂时没有需要跟进的投递。<br>投出去 10 天还没回应的会出现在这里。</div>';
      return;
    }
    box.innerHTML =
      '<div class="follow-list">' +
      d.items
        .map(function (it) {
          var meta = esc(it.company || '') + (it.city ? ' · ' + esc(it.city) : '');
          var link = it.url
            ? '<a class="apply-link" href="' + esc(it.url) + '" target="_blank" rel="noreferrer">去沟通 ↗</a>'
            : '';
          return (
            '<div class="follow-row"><div class="follow-main">' +
            '<div class="follow-title">' + esc(it.title || '未命名岗位') + '</div>' +
            '<div class="follow-meta">' + meta + '</div></div>' + link + '</div>'
          );
        })
        .join('') +
      '</div>';
  } catch (e) {
    box.innerHTML = '<div class="empty">' + esc(e.message || '加载失败') + '</div>';
  }
}

/** 记忆：画像槽位 + 最近情节 */
function renderHomeMemory(mem) {
  var box = document.getElementById('home-memory-box');
  if (!box) return;
  if (!mem) {
    box.innerHTML = '<div class="empty">记忆数据加载失败。</div>';
    return;
  }
  var LABELS = {
    cities: '城市', job_nature: '岗位类型', target_roles: '目标岗位',
    salary_floor: '薪资', edu_level: '学历', work_auth: '届别',
    hard_constraints: '硬性要求', excluded_companies: '排除公司',
    accept_outsourcing: '接受外包', accept_relocation: '接受异地',
  };
  var prof = mem.profile || {};
  var keys = Object.keys(prof).slice(0, 6);
  var slotHtml = keys.length
    ? keys
        .map(function (k) {
          var v = prof[k].value;
          var val = Array.isArray(v) ? v.join('、') : String(v == null ? '' : v);
          return (
            '<div class="mem-row"><span class="k">' + esc(LABELS[k] || k) +
            '</span><span class="v">' + esc(val) + '</span></div>'
          );
        })
        .join('')
    : '<div class="empty" style="padding:14px">还没有记住任何偏好。在对话里说一句「以后只找广州的」试试。</div>';

  var eps = (mem.episodes || []).slice(0, 3);
  var epHtml = eps.length
    ? '<div class="mem-eps">' +
      eps
        .map(function (e) {
          var s = e.summary || '';
          return (
            '<div class="mem-ep"><div class="mem-ep-topic">' + esc(e.topic || '') +
            '</div><div class="mem-ep-sum">' + esc(s.slice(0, 80)) +
            (s.length > 80 ? '…' : '') + '</div></div>'
          );
        })
        .join('') +
      '</div>'
    : '';

  box.innerHTML = slotHtml + epHtml;
}

/** 分数校准：各分数段的投递数与回应数 */
function renderHomeCalib(calib) {
  var box = document.getElementById('home-calib-box');
  if (!box) return;
  if (!calib) {
    box.innerHTML = '<div class="empty">校准数据加载失败。</div>';
    return;
  }
  var buckets = calib.buckets || [];
  var anyApplied = buckets.some(function (b) { return b.applied > 0; });
  if (!anyApplied) {
    box.innerHTML =
      '<div class="empty">还没有可用于校准的投递数据。<br>' +
      '<span style="font-size:11px">投够 20-30 家之后，这里能看出「哪个分数段真的更容易有回应」，' +
      '从而判断要不要调整匹配阈值。</span></div>';
    return;
  }
  var maxApplied = Math.max.apply(null, buckets.map(function (b) { return b.applied || 0; }));
  if (!maxApplied) maxApplied = 1;
  box.innerHTML = buckets
    .map(function (b) {
      var w = Math.round(((b.applied || 0) / maxApplied) * 100);
      var num = (b.applied || 0) + ' 投' + (b.replied ? ' · ' + b.replied + ' 回应' : '');
      return (
        '<div class="cal-row"><span class="cal-label">' + esc(b.label) + '</span>' +
        '<span class="cal-bar"><i style="width:' + w + '%"></i></span>' +
        '<span class="cal-num">' + num + '</span></div>'
      );
    })
    .join('');
}

/* ---------- 简历 ---------- */

const STATUS_META = {
  done: ['ok', '已解析'],
  parsing: ['info', '解析中'],
  pending: ['', '排队中'],
  partial: ['warn', '部分完成'],
  failed: ['bad', '失败'],
};

function renderResumes() {
  const box = document.getElementById('resume-list');
  document.getElementById('resume-count').textContent =
    state.resumes.length ? `共 ${state.resumes.length} 份` : '';

  if (!state.resumes.length) {
    box.innerHTML = '<div class="empty">还没有简历，先上传一份 PDF。</div>';
    return;
  }

  box.innerHTML = state.resumes.map((r) => {
    const [cls, label] = STATUS_META[r.parse_status] || ['', r.parse_status];
    const kind = r.source_kind === 'scanned' ? '扫描件 OCR'
      : r.source_kind === 'text_layer' ? '文本层' : '类型未知';
    const pages = r.page_count ? `${r.page_count} 页` : '页数未知';
    const err = r.parse_error
      ? `<div class="item-meta" style="color:var(--danger)">${esc(r.parse_error)}</div>` : '';
    return `
      <div class="item">
        <div class="item-row">
          <div class="item-main">
            <div class="item-title">
              ${r.is_default ? '<span class="badge ok">主简历</span>' : ''}
              <span>${esc(r.file_name)}</span>
              <span class="badge ${cls}">${label}</span>
              ${r.has_profile ? '<span class="badge info">可匹配</span>' : ''}
            </div>
            <div class="item-meta">${kind} · ${pages} · #${r.id}</div>
            ${err}
          </div>
          <div class="item-actions">
            <button class="small" data-view-resume="${r.id}">查看</button>
            ${!r.is_default && r.has_profile ? `<button class="small" data-set-default="${r.id}">设为主简历</button>` : ''}
            <button class="small" data-reparse="${r.id}">重解析</button>
            <button class="small danger" data-delete="${r.id}">删除</button>
          </div>
        </div>
        <div class="resume-body" data-body="${r.id}"></div>
      </div>`;
  }).join('');

  staggerList(box);

  box.querySelectorAll('[data-view-resume]').forEach((btn) => {
    btn.addEventListener('click', () => toggleResumeDetail(btn));
  });

  box.querySelectorAll('[data-set-default]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await withLoading(btn, '设置中', async () => {
        try {
          await api(`/api/resumes/${btn.dataset.setDefault}/default`, { method: 'PUT' });
          toast('已设为主简历：匹配、建议、定制、HR 回复都将默认用它');
          await loadResumes();
        } catch (e) { toast(e.message, true); }
      });
    });
  });

  box.querySelectorAll('[data-reparse]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await withLoading(btn, '提交中', async () => {
        try {
          await api(`/api/resumes/${btn.dataset.reparse}/reparse`, { method: 'POST' });
          toast('已提交重新解析');
          await loadResumes();
        } catch (e) { toast(e.message, true); }
      });
    });
  });

  box.querySelectorAll('[data-delete]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const id = btn.dataset.delete;
      if (!confirm(`彻底删除简历 #${id}？数据库记录与磁盘上的原始 PDF 都会被删除，无法恢复。`)) return;
      await withLoading(btn, '删除中', async () => {
        try {
          const res = await api(`/api/resumes/${id}`, { method: 'DELETE' });
          toast(res.file_removed ? '已删除（含磁盘文件）' : '已删除');
          await loadResumes();
        } catch (e) { toast(e.message, true); }
      });
    });
  });
}

/**
 * 展开/收起简历详情。内容按需拉取：列表要轮询刷新，
 * 每次刷新都把所有人的画像一起带上会让轮询变重。
 */
async function toggleResumeDetail(btn) {
  const id = btn.dataset.viewResume;
  const card = btn.closest('.item');
  const body = card.querySelector(`[data-body="${id}"]`);
  if (!body) return;

  if (body.classList.contains('open')) {
    body.classList.remove('open');
    btn.textContent = '查看';
    return;
  }

  if (!body.dataset.loaded) {
    btn.disabled = true;
    btn.textContent = '读取中…';
    try {
      const detail = await api(`/api/resumes/${id}`);
      body.innerHTML = renderResumeDetail(detail);
      body.dataset.loaded = '1';
    } catch (e) {
      toast(e.message, true);
      btn.textContent = '查看';
      btn.disabled = false;
      return;
    }
    btn.disabled = false;
  }
  body.classList.add('open');
  btn.textContent = '收起';
}

/** 简历画像 + 系统实际读到的原文。两者并排才能判断字段抽错是版面问题还是模型问题。
 *
 *  这里展示的是「简历画像」—— LLM 从文件里抽出的客观事实。
 *  别和对话页的「求职偏好」混：偏好是用户说的话（筛岗位用），
 *  这份画像是简历里的事实（算匹配分、定制简历用）。
 */
function renderResumeDetail(detail) {
  const p = detail.profile;
  const fileLink = `<a class="jd-link" href="/api/resumes/${detail.id}/file" target="_blank" rel="noreferrer">打开原始 PDF ↗</a>`;

  if (!p) {
    return `
      <div class="jd-meta">${fileLink}</div>
      <div class="empty">还没有解析出画像（状态：${esc(detail.parse_status)}）。${detail.parse_error ? '原因：' + esc(detail.parse_error) : ''}</div>`;
  }

  const b = p.basic || {};
  const kv = [
    ['学历', b.edu_level],
    ['统招', b.edu_fulltime === true ? '是' : b.edu_fulltime === false ? '否' : '未标注'],
    ['学校', b.school],
    ['专业', b.major],
    ['毕业年份', b.graduation_year],
    ['工作年限', b.work_years != null ? `${b.work_years} 年` : null],
    ['当前城市', b.current_city],
  ].filter(([, v]) => v != null && v !== '');

  const skills = (p.skills || [])
    .map((s) => (typeof s === 'string' ? s : s.name))
    .filter(Boolean);

  const exps = (p.experiences || []).map((e) => `
    <div class="tl-item">
      <div class="tl-head">${esc([e.company, e.title].filter(Boolean).join(' · ') || '未命名经历')}</div>
      <div class="tl-meta">${esc([e.city, [e.start, e.end || '至今'].filter(Boolean).join(' → ')].filter(Boolean).join(' · '))}</div>
      ${(e.highlights || []).length
        ? `<ul class="tl-list">${e.highlights.map((h) => `<li>${esc(h)}</li>`).join('')}</ul>` : ''}
    </div>`).join('');

  const projects = (p.projects || []).map((x) => `
    <div class="tl-item">
      <div class="tl-head">${esc(x.name || '未命名项目')}${x.role ? ' · ' + esc(x.role) : ''}</div>
      ${(x.tech || []).length ? `<div class="tl-meta">${esc(x.tech.join(' / '))}</div>` : ''}
      ${(x.highlights || []).length
        ? `<ul class="tl-list">${x.highlights.map((h) => `<li>${esc(h)}</li>`).join('')}</ul>` : ''}
    </div>`).join('');

  // 摘要横幅：用户最常问的两个问题（"这解析出了什么" / "解析结果用来干嘛"）
  // 一次说清。技能数和项目数直接给数字，比让他自己数 chips 靠谱
  const summary = `<div class="profile-summary">
    <div class="profile-summary-main">
      <b>简历画像</b>：从这份文件里解析出的客观事实
    </div>
    <div class="profile-summary-stats">
      <span><b>${kv.length}</b> 项基本信息</span>
      <span><b>${skills.length}</b> 个技能</span>
      <span><b>${(p.projects || []).length}</b> 个项目</span>
      <span><b>${(p.experiences || []).length}</b> 段经历</span>
    </div>
    <div class="profile-summary-note">
      这份画像用来<b>算匹配分</b>、<b>跟 JD 比对技能缺口</b>、<b>定制简历</b>。
      你在对话里说的求职意愿（目标城市、岗位类型）不在这里，去「对话」页右上角「求职偏好」看。
    </div>
  </div>`;

  // 联系方式单独一块：它是从原文读出来存本地的，**不进 prompt**
  // （送模型前会被剔成 [姓名]/[手机]）。用户填投递表单时要用，所以放出来
  const c = detail.contact || {};
  const contactRows = [
    ['姓名', c.name], ['手机', c.phone], ['邮箱', c.email],
  ].filter(([, v]) => v);
  const contactBlock = contactRows.length
    ? `<div class="sec-title">联系方式</div>
       <div class="contact-box">
         ${contactRows.map(([k, v]) => `<div class="contact-row"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`).join('')}
         <p class="hint" style="margin:8px 0 0">
           这些值只存在本机，<b>不会发给模型</b>（送模型前会被替换成 [姓名]/[手机]/[邮箱]）。
         </p>
       </div>`
    : '';

  return `
    ${summary}
    <div class="jd-meta">${fileLink}</div>
    ${contactBlock}
    <div class="kv">
      ${kv.map(([k, v]) => `<div class="kv-item"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`).join('')}
    </div>
    ${skills.length ? `<div class="sec-title">技能</div><div class="chips">${skills.map((s) => `<span class="chip">${esc(s)}</span>`).join('')}</div>` : ''}
    ${exps ? `<div class="sec-title">工作经历</div><div class="timeline">${exps}</div>` : ''}
    ${projects ? `<div class="sec-title">项目经历</div><div class="timeline">${projects}</div>` : ''}
    ${detail.extract_meta && detail.extract_meta.quality
      ? `<div class="sec-title">抽取质量</div>
         <div class="item-meta">策略 ${esc(detail.extract_meta.strategy || 'segments')} ·
           质量分 ${detail.extract_meta.quality.score} ·
           ${detail.extract_meta.quality.ok ? '通过' : '未通过（已自动换策略重试）'}</div>
         ${(detail.extract_meta.attempts || []).length > 1
            ? `<ul class="tl-list">${detail.extract_meta.attempts.map((a) => `<li>${
                esc(a.strategy)}${a.error ? '：' + esc(a.error) : '：质量分 ' + a.score}${a.detail ? '（' + esc(a.detail) + '）' : ''}</li>`).join('')}</ul>`
            : ''}`
      : ''}
    ${detail.text ? `<div class="sec-title">系统读到的原文（按阅读顺序还原）</div><pre class="raw-text">${esc(detail.text)}</pre>` : ''}
  `;
}

async function loadResumes() {
  try {
    const data = await api('/api/resumes');
    state.resumes = data.items || [];
    renderResumes();
    fillResumeSelects();
    schedulePoll();
  } catch (e) {
    toast(e.message, true);
  }
}

/** 有未完成的解析就 2 秒后重新拉列表，直到全部结束 */
function schedulePoll() {
  clearTimeout(state.pollTimer);
  const busy = state.resumes.some((r) => r.parse_status === 'parsing' || r.parse_status === 'pending');
  if (busy) {
    state.pollTimer = setTimeout(loadResumes, 2000);
  }
}

function fillResumeSelects() {
  const usable = state.resumes.filter((r) => r.has_profile);
  const targets = [
    ['match-resume', '选择简历'],
    ['review-resume', '选择简历'],
    ['job-sort-resume', '不排序'],
  ];
  for (const [id, placeholder] of targets) {
    const sel = document.getElementById(id);
    if (!sel) continue; // 岗位页的排序控件在旧版页面里可能不存在，跳过即可
    const prev = sel.value;
    sel.innerHTML = '<option value="">' + placeholder + '</option>' +
      usable.map((r) => `<option value="${r.id}">#${r.id} ${esc(r.file_name)}</option>`).join('');
    if (prev && usable.some((r) => String(r.id) === prev)) sel.value = prev;
  }

  // 匹配页默认选主简历：每次进来都要手动挑一份很烦，而"主简历"本来就是这层语义。
  // 只对匹配页做，建议页/排序控件保持空值（它们的语义是"可选"）。
  const matchSel = document.getElementById('match-resume');
  if (matchSel && !matchSel.value && usable.length) {
    const primary = usable.find((r) => r.is_default) || usable[0];
    matchSel.value = primary.id;
  }
}

// 拖放上传：整块 upload-zone 都是投放目标。
// 为什么必须支持拖放：用户的简历通常就在桌面/文件夹里，
// 拖进来比"点开文件对话框再找三层目录"快得多。
const uploadZone = document.getElementById('upload-zone');
if (uploadZone) {
  ['dragenter', 'dragover'].forEach((ev) => {
    uploadZone.addEventListener(ev, (e) => {
      e.preventDefault();
      uploadZone.classList.add('dragover');
    });
  });
  ['dragleave', 'drop'].forEach((ev) => {
    uploadZone.addEventListener(ev, (e) => {
      e.preventDefault();
      uploadZone.classList.remove('dragover');
    });
  });
  uploadZone.addEventListener('drop', async (e) => {
    const file = e.dataTransfer?.files?.[0];
    if (!file) return;
    // 把文件塞进 input，复用后面的上传逻辑
    const dt = new DataTransfer();
    dt.items.add(file);
    const input = document.getElementById('resume-file');
    input.files = dt.files;
    uploadZone.classList.add('has-file');
    document.querySelector('.upload-text b').textContent = file.name;
    await doUpload(document.getElementById('btn-upload'));
  });
  // 选了文件后显示文件名（否则用户看不出选了什么）
  document.getElementById('resume-file').addEventListener('change', (e) => {
    const f = e.target.files?.[0];
    if (!f) return;
    uploadZone.classList.add('has-file');
    document.querySelector('.upload-text b').textContent = f.name;
  });
}

document.getElementById('btn-upload').addEventListener('click', async (ev) => {
  const input = document.getElementById('resume-file');
  if (!input.files.length) { toast('先选择一个 PDF 或 DOCX 文件', true); return; }

  await doUpload(ev.currentTarget);
});

async function doUpload(btn) {
  const input = document.getElementById('resume-file');
  if (!input.files.length) {
    toast('先选择一个 PDF 或 DOCX 文件', true);
    return;
  }
  await withLoading(btn, '上传中', async () => {
    const form = new FormData();
    form.append('file', input.files[0]);
    setStatus('upload-status', '上传中…', 'busy');
    try {
      const res = await api('/api/resumes/upload', { method: 'POST', body: form });
      setStatus('upload-status',
        res.reused ? `已存在，复用 #${res.resume_id} 并重新解析` : `已接收 #${res.resume_id}，正在解析…`, 'busy');
      input.value = '';
      document.getElementById('upload-zone')?.classList.remove('has-file');
      await loadResumes();
    } catch (e) {
      setStatus('upload-status', e.message, 'error');
    }
  });
}

/** 合并多份简历成一份统一画像。
 *
 *  为什么需要：同一个人会针对不同岗位准备多份简历（投后端强调 Java/Redis、
 *  投底层强调 C++/epoll、投 Agent 强调 RAG/MCP）。每份都是「部分真相」，
 *  而匹配要用全集 —— 投后端岗时，底层版没写的 Redis 也该算数。
 *
 *  不做成自动：用户可能同时维护「实习版」和「社招版」，这两份不该混。
 */
async function mergeProfiles(ev) {
  const box = document.getElementById('merge-result');
  // 合并要跑语义归并（每段经历/项目一次模型调用），5 份简历约 20 秒。
  // 不给预期时间的话，用户会以为卡死了
  box.innerHTML = `<div class="empty">
    合并中…正在做语义归并（同一件事的不同写法会压成一条）<br>
    <span style="font-size:12px;color:var(--faint)">约 15–30 秒</span>
  </div>`;
  await withLoading(ev.currentTarget, '合并中', async () => {
    let data;
    try {
      data = await api('/api/resumes/merge', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({}),
      });
    } catch (e) {
      box.innerHTML = `<div class="empty" style="color:var(--danger)">合并失败：${esc(e.message)}</div>`;
      return;
    }
    renderMergeResult(box, data);
  });
}

function renderMergeResult(box, d) {
  const b = d.basic || {};
  const kv = [
    ['学历', b.edu_level],
    ['学校', b.school],
    ['专业', b.major],
    ['毕业年份', b.graduation_year],
    ['工作年限', b.work_years != null ? `${b.work_years} 年` : null],
    ['当前城市', b.current_city],
  ].filter(([, v]) => v != null && v !== '');

  const skills = (d.skills || []).map((s) => (typeof s === 'string' ? s : s.name)).filter(Boolean);

  const projects = (d.projects || []).map((x) => `
    <div class="tl-item">
      <div class="tl-head">${esc(x.name || '未命名项目')}${x.role ? ' · ' + esc(x.role) : ''}</div>
      ${(x.tech || []).length ? `<div class="tl-meta">${esc(x.tech.join(' / '))}</div>` : ''}
      ${(x.highlights || []).length
        ? `<ul class="tl-list">${x.highlights.map((h) => `<li>${esc(h)}</li>`).join('')}</ul>` : ''}
    </div>`).join('');

  const exps = (d.experiences || []).map((e) => `
    <div class="tl-item">
      <div class="tl-head">${esc([e.company, e.title].filter(Boolean).join(' · ') || '未命名经历')}</div>
      <div class="tl-meta">${esc([e.city, [e.start, e.end || '至今'].filter(Boolean).join(' → ')].filter(Boolean).join(' · '))}</div>
      ${(e.highlights || []).length
        ? `<ul class="tl-list">${e.highlights.map((h) => `<li>${esc(h)}</li>`).join('')}</ul>` : ''}
    </div>`).join('');

  const sources = (d.resumes || []).map((r) => `#${r.resume_id} ${esc(r.file_name || '')}`);

  box.innerHTML = `
    <div class="merge-summary">
      <b>合并结果</b>：技能 <b>${skills.length}</b> 个 · 项目 <b>${(d.projects || []).length}</b> 个 ·
      经历 <b>${(d.experiences || []).length}</b> 段
      <div class="item-meta" style="margin-top:6px">来源：${sources.join('、') || '—'}</div>
      ${(d.notes || []).length ? `<div class="item-meta">${d.notes.map((n) => esc(n)).join('<br>')}</div>` : ''}
    </div>
    <div class="kv">
      ${kv.map(([k, v]) => `<div class="kv-item"><span class="k">${esc(k)}</span><span class="v">${esc(v)}</span></div>`).join('')}
    </div>
    ${skills.length ? `<div class="sec-title">技能（${skills.length}）</div><div class="chips">${skills.map((s) => `<span class="chip">${esc(s)}</span>`).join('')}</div>` : ''}
    ${exps ? `<div class="sec-title">工作经历</div><div class="timeline">${exps}</div>` : ''}
    ${projects ? `<div class="sec-title">项目经历</div><div class="timeline">${projects}</div>` : ''}
  `;
}

document.getElementById('btn-merge').addEventListener('click', mergeProfiles);

/** 按岗位定制简历：调用后端改 DOCX，逐条展示改动与被拒原因 */
async function tailorForJob(btn) {
  const jobId = btn.dataset.tailor;
  const card = btn.closest('.match-card');
  const body = card.querySelector('.tailor-body');
  const resumeId = document.getElementById('match-resume').value;
  if (!resumeId) { toast('先选择一份简历', true); return; }

  body.classList.add('open');
  body.innerHTML = '<div class="tailor-loading">正在按岗位改写，约 20–150 秒（模型网关较慢时）…</div>';
  btn.disabled = true;
  try {
    const data = await api(`/api/resumes/${resumeId}/tailor/${jobId}`, { method: 'POST' });
    renderTailor(body, data);
    if (data.accepted > 0) {
      toast(`已生成定制版：${data.accepted} 处改动`);
    } else {
      toast(data.note || '模型判断无需改动');
    }
  } catch (e) {
    body.innerHTML = `<div class="tailor-empty" style="color:var(--danger)">${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
  }
}

// 三种来源的交代方式。用户最在意"是不是我原来那份"，所以必须说清
const ORIGIN_NOTE = {
  docx: '在你的原 Word 上只改文字，版式与样式未改动',
  pdf_converted: '原文件是 PDF，已按原版式转成 Word 后只改文字。PDF 没有段落结构，转换时相邻行可能被合并成一段（尤其条目间距较紧时），下载后建议扫一眼分段',
  rebuilt: '原 PDF 无法保版式转换，这份是按内容重建的，版式不是你的原版',
};

function renderTailor(box, data) {
  const diffs = (data.diff || []).filter((d) => d.accepted);
  const rejected = data.rejected || [];
  const originNote = ORIGIN_NOTE[data.origin] || ORIGIN_NOTE.rebuilt;
  const originWarn = data.origin === 'rebuilt';

  box.innerHTML = `
    <div class="tailor-panel">
      <div class="tailor-head">
        <span class="tailor-title">定制结果</span>
        <span class="badge ok">${data.accepted} 处改动</span>
        ${rejected.length ? `<span class="badge warn">${rejected.length} 处被拒</span>` : ''}
        <span class="count">¥${(data.cost_cny || 0).toFixed(4)}</span>
        ${data.download_url
          ? `<a class="tailor-download" href="${data.download_url}" target="_blank" rel="noreferrer">下载 Word ↓</a>`
          : ''}
      </div>
      <p class="tailor-note"${originWarn ? ' style="color:var(--danger)"' : ''}>${esc(originNote)}${data.summary ? ' · ' + esc(data.summary) : ''}</p>
      ${renderAts(data.ats)}
      ${data.hintTotal && data.accepted < data.hintTotal ? `
        <p class="tailor-note" style="color:var(--text-2)">
          诊断共 ${data.hintTotal} 条，本次自动应用 ${data.accepted} 处。其余涉及时间线、项目名、期望城市、经历缺失，
          需要你先确认真实情况才能改 —— 程序不会替你编一段没发生过的经历，也不会替你决定去哪个城市。
        </p>` : ''}
      ${data.accepted === 0 && data.download_url
        ? `<div class="tailor-empty">这一版没有自动改动：${esc(data.note || '')}。文件已按原文输出，可以在 Word 里自己补。</div>`
        : ''}
      ${diffs.map((d) => `
        <div class="tailor-diff">
          <div class="diff-row"><span class="diff-tag">原文</span><span class="diff-before">${esc(d.before)}</span></div>
          <div class="diff-row"><span class="diff-tag after">改后</span><span class="diff-after">${esc(d.after)}</span></div>
          <div class="diff-why">${esc(d.reason || '')}${d.evidence ? ' · 依据：' + esc(d.evidence) : ''}</div>
        </div>`).join('')}
      ${rejected.length ? `
        <div class="tailor-rejected">
          <div class="sec-title">未采纳的改动（附原因）</div>
          ${rejected.map((r) => `<div class="rej-row"><span class="rej-why">${esc(r.why)}</span><span class="rej-text">${esc((r.text || '').slice(0, 60))}</span></div>`).join('')}
        </div>` : ''}
    </div>`;
}

/** 定制简历按钮同样用事件委托（卡片会整体重建） */
document.getElementById('match-result').addEventListener('click', (ev) => {
  const btn = ev.target.closest('[data-tailor]');
  if (!btn) return;
  tailorForJob(btn);
});

/* ---------- 岗位 ---------- */

/** 平台名与颜色：Boss 蓝、猎聘橙、智联绿、手动灰 */
const PLATFORM_META = {
  boss: { label: 'BOSS直聘', cls: 'boss' },
  liepin: { label: '猎聘', cls: 'liepin' },
  zhaopin: { label: '智联招聘', cls: 'zhaopin' },
  careers: { label: '官网', cls: 'careers' },
  manual: { label: '手动粘贴', cls: 'manual' },
};

function platformBadge(source) {
  const meta = PLATFORM_META[source];
  if (!meta) return '';
  return `<span class="badge plat ${meta.cls}">${meta.label}</span>`;
}

function renderPlatformBar() {
  const bar = document.getElementById('platform-bar');
  const counts = state.jobSources || {};
  const total = Object.values(counts).reduce((a, b) => a + b, 0);
  const items = [
    ['', '全部平台', total],
    ...Object.entries(PLATFORM_META).map(([key, meta]) => [key, meta.label, counts[key] || 0]),
  ].filter(([key, , n]) => key !== '' || n > 0);

  bar.innerHTML = items.map(([key, label, n]) => `
    <button class="plat-chip ${state.jobSource === key ? 'active' : ''}" data-source="${key}">
      ${label}<span class="n">${n}</span>
    </button>`).join('');

  bar.querySelectorAll('[data-source]').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.jobSource = btn.dataset.source;
      renderPlatformBar();
      renderJobs();
    });
  });
}

function renderJobs() {
  const box = document.getElementById('job-list');
  const scored = Object.keys(state.jobScores).length > 0;

  // 有分数时排序：默认按分数降序（最直观），也可切成"通过优先"（与匹配页同口径）。
  // 分数是本地规则算的，切换简历可以即时重排，不花模型调用
  const ORDER = { pass: 0, confirm: 1, reject: 2 };
  const mode = document.getElementById('job-sort-mode').value;
  const visible = state.jobSource
    ? state.jobs.filter((j) => (j.source || 'manual') === state.jobSource)
    : state.jobs;

  // 计数必须跟着筛选走。原来固定用 state.jobs.length，
  // 点「官网」筛出 36 条，头上还写「共 149 个」—— 看起来像筛选没生效。
  document.getElementById('job-count').textContent = !state.jobs.length
    ? ''
    : state.jobSource
      ? `共 ${visible.length} 个 / 全库 ${state.jobs.length} 个`
      : `共 ${state.jobs.length} 个`;

  const jobs = scored
    ? [...visible].sort((a, b) => {
      const sa = state.jobScores[a.id];
      const sb = state.jobScores[b.id];
      if (!sa && !sb) return b.id - a.id;
      if (!sa) return 1;
      if (!sb) return -1;
      if (mode === 'decision') {
        const da = ORDER[sa.decision] ?? 3;
        const db = ORDER[sb.decision] ?? 3;
        return da - db || (sb.score ?? 0) - (sa.score ?? 0);
      }
      return (sb.score ?? 0) - (sa.score ?? 0);
    })
    : visible;

  if (!jobs.length) {
    box.innerHTML = state.jobSource
      ? `<div class="empty">${PLATFORM_META[state.jobSource]?.label || state.jobSource} 下还没有岗位</div>`
      : '<div class="empty">还没有岗位，先粘贴一条 JD，或用插件从招聘网站抓取</div>';
  } else {
    box.innerHTML = jobs.map((j) => {
      const exp = j.exp_min != null
        ? `${j.exp_min}${j.exp_max != null ? '–' + j.exp_max : '+'} 年`
        : '年限未标';
      const must = (j.must_have_skills || []);
      // 技能用 chip 展示而不是拼成一行：一行几十个字很难扫。
      // 但抽取出的技能常是整句要求，所以 chip 要截断 + hover 看全文
      const chips = must.slice(0, 6)
        .map((s) => `<span class="chip chip-clip" title="${esc(s)}">${esc(s)}</span>`).join('');
      const more = must.length > 6 ? `<span class="chip">+${must.length - 6}</span>` : '';
      const sc = state.jobScores[j.id];
      const decide = sc
        ? `<span class="badge ${sc.decision === 'pass' ? 'ok' : sc.decision === 'reject' ? 'bad' : 'warn'}">${
          { pass: '通过', confirm: '待确认', reject: '否决' }[sc.decision] || sc.decision}</span>`
        : '';
      const scoreTag = sc && sc.score != null ? `<span class="score">${sc.score} 分</span>` : '';
      return `
        <div class="item">
          <div class="item-row">
            <div class="item-main">
              <div class="item-title">
                <span>${esc(j.title || '（未抽取标题）')}</span>
                ${decide}
                ${platformBadge(j.source || 'manual')}
                ${j.job_nature ? `<span class="badge">${esc(j.job_nature)}</span>` : ''}
                ${(j.graduate_years || []).length
                  ? `<span class="badge info">${j.graduate_years.join('/')} 届</span>` : ''}
                ${j.edu_level ? `<span class="badge">${esc(j.edu_level)}</span>` : ''}
                ${j.city ? `<span class="badge">${esc(j.city)}</span>` : ''}
                ${j.detail_level === 'full' ? '<span class="badge ok">完整 JD</span>'
                  : j.detail_level === 'digest' ? '<span class="badge warn">仅摘要</span>' : ''}
                ${j.integrity ? `<span class="badge bad" title="${esc(j.integrity.summary || '')}">JD 有可疑内容</span>` : ''}
                ${scoreTag}
              </div>
              <div class="item-meta">${esc(exp)} · #${j.id}${j.url ? ' · <a class="jd-link" href="' + esc(j.url) + '" target="_blank" rel="noreferrer">原站链接 ↗</a>' : ''}</div>
              ${j.integrity ? `<div class="jd-warn">${esc(j.integrity.summary || '')}${
                (j.integrity.instruction_like || [])[0]
                  ? `<div class="jd-warn-quote">「${esc(j.integrity.instruction_like[0])}」</div>` : ''
              }</div>` : ''}
              ${must.length
                ? `<div class="chips" style="margin-top:6px">${chips}${more}</div>`
                : `<div class="item-meta" style="margin-top:6px;color:var(--faint)">未列出必备技能</div>`}
            </div>
            <div class="item-actions">
              <button class="small" data-view-job="${j.id}">查看 JD</button>
              <button class="small" data-workbench="${j.id}">工作台</button>
            </div>
          </div>
          <div class="jd-body" data-job-body="${j.id}"></div>
        </div>`;
    }).join('');

    staggerList(box);

    box.querySelectorAll('[data-view-job]').forEach((btn) => {
      btn.addEventListener('click', () => toggleJobDetail(btn));
    });
  }

  const sel = document.getElementById('review-job');
  const prev = sel.value;
  sel.innerHTML = '<option value="">不指定（普适体检）</option>' +
    state.jobs.map((j) => `<option value="${j.id}">#${j.id} ${esc(j.title || '未命名')}</option>`).join('');
  if (prev) sel.value = prev;
}

async function toggleJobDetail(btn) {
  const id = btn.dataset.viewJob;
  const card = btn.closest('.item');
  const body = card.querySelector(`[data-job-body="${id}"]`);
  if (!body) return;

  if (body.classList.contains('open')) {
    body.classList.remove('open');
    btn.textContent = '查看 JD';
    return;
  }

  if (!body.dataset.loaded) {
    btn.disabled = true;
    btn.textContent = '读取中…';
    try {
      const d = await api(`/api/jobs/${id}`);
      const p = d.profile || {};
      const chips = (list, label) => ((list || []).length
        ? `<div class="jd-skills"><span class="skill-label">${label}</span>${list
          .map((s) => `<span class="skill-chip">${esc(s)}</span>`).join('')}</div>`
        : '');
      // 卡片顶部已经列过必备技能（最多 6 条），这里只在被截断时补全，
      // 否则同一组 chip 会在同一张卡上出现两次
      const mustAll = p.must_have_skills || [];
      const mustExtra = mustAll.length > 6 ? chips(mustAll.slice(6), '必备（续）') : '';
      body.innerHTML = `
        <div class="jd-meta">
          <span class="badge ${d.detail_level === 'full' ? 'ok' : 'warn'}">
            ${d.detail_level === 'full' ? '完整 JD' : '仅列表摘要'}
          </span>
          ${d.url
            ? `<a class="jd-link" href="${esc(d.url)}" target="_blank" rel="noreferrer">在原网站打开 ↗</a>`
            : ''}
        </div>
        ${chips(p.nice_to_have_skills, '加分')}
        ${mustExtra}
        <pre class="jd-text">${esc(d.raw_text || '（没有保存 JD 原文）')}</pre>`;
      body.dataset.loaded = '1';
    } catch (e) {
      toast(e.message, true);
      btn.textContent = '查看 JD';
      btn.disabled = false;
      return;
    }
    btn.disabled = false;
  }
  body.classList.add('open');
  btn.textContent = '收起';
}

async function loadJobs() {
  try {
    const data = await api('/api/jobs?limit=1000');
    state.jobs = data.items || [];
    state.jobSources = data.sources || {};
    renderPlatformBar();
    renderJobs();
    // 正在按匹配度排序时，新入库或重抽过的岗位需要重新算分
    const selected = document.getElementById('job-sort-resume').value;
    if (selected) await loadJobScores(selected);
  } catch (e) {
    toast(e.message, true);
  }
}

/** 拉一份「岗位 -> 分数」的轻量表并重排。纯本地规则，不花模型调用 */
async function loadJobScores(resumeId) {
  if (!resumeId) {
    state.jobScores = {};
    renderJobs();
    return;
  }
  try {
    const data = await api(`/api/resumes/${resumeId}/job-scores`);
    const map = {};
    for (const item of data.items || []) map[item.job_id] = item;
    state.jobScores = map;
    renderJobs();
  } catch (e) {
    toast(e.message, true);
  }
}

document.getElementById('job-sort-resume').addEventListener('change', (ev) => {
  loadJobScores(ev.currentTarget.value);
});
document.getElementById('job-sort-mode').addEventListener('change', () => {
  renderJobs();
});

document.getElementById('btn-ingest').addEventListener('click', async (ev) => {
  const text = document.getElementById('jd-text').value.trim();
  if (text.length < 30) { toast('JD 太短，至少 30 个字符', true); return; }

  await withLoading(ev.currentTarget, '解析中…', async () => {
    setStatus('ingest-status', '抽取字段中，约 10–20 秒…', 'busy');
    try {
      const res = await api('/api/jobs/ingest', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ source: 'manual', raw_text: text }),
      });
      setStatus('ingest-status', `已入库 #${res.job_id}（¥${res.cost_cny}）`, 'done');
      document.getElementById('jd-text').value = '';
      await loadJobs();
    } catch (e) {
      setStatus('ingest-status', e.message, 'error');
    }
  });
});

/* ---------- 匹配 ---------- */

const DECISION_LABEL = { pass: '通过', confirm: '待确认', reject: '否决' };

/* ---------- 匹配理由列表 ---------- */

// 语义判定那条理由是"JD 要求 ← 简历原句"，往往很长（实测单条 240 字）。
// 2026-12-15 端到端：语义判定覆盖率从 10% 修到全量后，一个岗位卡片
// 最多堆出 606 字 / 9 行，把「能投」列表变成了文字墙 ——
// 后端改好了，前端没跟上，等于白改。
//
// 处理口径：
//   · 普通理由（技能命中 3/4、年限符合…）照常一行一条，它们很短
//   · 语义判定那条只显示 JD 侧，简历原句折进 details —— 用户想核实时点开
//   · 超过 2 条普通理由时折叠，避免卡片过长
function renderReasons(reasons, opts = {}) {
  const all = (reasons || [])
    // 缺口在下面单独用红字列出，这里跳过避免同一句话说两遍
    .filter((r) => !r.startsWith('未覆盖的必备技能'));
  if (!all.length) return '';

  const limit = opts.limit == null ? 4 : opts.limit;
  const head = all.slice(0, limit);
  const rest = all.slice(limit);

  const one = (r) => {
    const m = r.match(/^语义判定补上：JD「(.+?)」← 简历「(.*)」$/);
    if (!m) return `<li>${esc(r)}</li>`;
    const [, jd, resume] = m;
    // 简历原句常常 100+ 字：默认只露前 40 字，点开看全
    const short = resume.length > 40 ? resume.slice(0, 40) + '…' : resume;
    return `<li class="reason-semantic">
      <span class="rs-jd">${esc(jd)}</span>
      <span class="rs-arrow">←</span>
      <span class="rs-ev">${esc(short)}</span>
      ${resume.length > 40
        ? `<details class="rs-more"><summary>依据</summary><q>${esc(resume)}</q></details>`
        : ''}
    </li>`;
  };

  return `<ul class="reason-list">
    ${head.map(one).join('')}
    ${rest.length ? `<details class="rs-rest"><summary>另外 ${rest.length} 条</summary><ul class="reason-list">${rest.map(one).join('')}</ul></details>` : ''}
  </ul>`;
}


/* ---------- 岗位横向对比 ---------- */

// 上限 4 个。不是界面限制，是承认"选太多等于没选" ——
// 求职者真实的纠结通常在两三个之间，列越宽越难权衡。
const CMP_MAX = 4;

function updateCmpBar() {
  const bar = document.getElementById('cmp-bar');
  if (!bar) return;
  const n = state.compare.size;
  bar.hidden = n === 0;
  const count = document.getElementById('cmp-count');
  if (count) count.textContent = String(n);
  const btn = document.getElementById('btn-cmp');
  if (btn) {
    btn.disabled = n < 2;
    btn.textContent = n < 2 ? '至少选 2 个' : `对比这 ${n} 个`;
  }
  // 批量定制 1 个也能跑（只改一份也值得），和对比的"至少 2 个"不同
  const batch = document.getElementById('btn-tailor-batch');
  if (batch) batch.disabled = n === 0;
}

async function showCompare() {
  const panel = document.getElementById('cmp-panel');
  const items = (state.matches?.items || []).filter((i) => state.compare.has(String(i.job_id)));
  if (!panel || items.length < 2) return;

  panel.innerHTML = '<div class="panel"><div class="empty">加载中…</div></div>';
  // 薪资与城市不在匹配结果里（那层只关心决策），要单独取一次
  const details = await Promise.all(
    items.map((i) => api(`/api/jobs/${i.job_id}`).catch(() => null)),
  );

  const col = (fn) => items.map((item, idx) => `<td>${fn(item, idx)}</td>`).join('');
  const rows = [
    ['公司', col((i) => esc(i.company || '—'))],
    [
      '城市 / 薪资',
      col((i, idx) => {
        const d = details[idx] || {};
        const city = (d.profile && d.profile.city) || '未标注';
        const salary = d.salary ? ' · ' + d.salary : '';
        return esc(city) + esc(salary);
      }),
    ],
    [
      '结论',
      col((i) => {
        const cls = i.decision === 'pass' ? 'ok' : i.decision === 'reject' ? 'bad' : 'warn';
        return `<span class="badge ${cls}">${DECISION_LABEL[i.decision] || i.decision}</span>`;
      }),
    ],
    ['信息完整度', col((i) => (i.confidence != null ? Math.round(i.confidence * 100) + '%' : '—'))],
    ['参考分', col((i) => (i.score != null ? String(i.score) : esc(i.score_note || '未评分')))],
    [
      '缺口技能',
      col((i) => {
        const missed = i.missed_skills || [];
        return missed.length
          ? `<span class="missed">${esc(missed.join('、'))}</span>`
          : '<span class="ok-text">无</span>';
      }),
    ],
  ];

  panel.innerHTML = `
    <div class="panel">
      <div class="panel-head">
        <h2>岗位对比</h2>
        <button class="small" id="btn-cmp-close" style="margin-left:auto">收起</button>
      </div>
      <div class="cmp-wrap">
        <table class="cmp-table">
          <thead><tr><th>对比项</th>${items
            .map((i) => `<th>${esc(i.title || '未命名岗位')}</th>`)
            .join('')}</tr></thead>
          <tbody>${rows.map(([label, cells]) => `<tr><th>${label}</th>${cells}</tr>`).join('')}</tbody>
        </table>
      </div>
      <p class="hint">缺口一栏逐项列出。如果几列缺的是同一项，说明它是这批岗位的共性门槛。</p>
    </div>`;

  panel.querySelector('#btn-cmp-close').addEventListener('click', () => {
    panel.innerHTML = '';
  });
}

function renderMatches(data) {
  const box = document.getElementById('match-result');
  const counts = data.counts || {};
  // 供「岗位对比」取字段用。不重新请求接口 —— 对比必须和列表看到的是同一批数据
  state.matches = data;

  // 全库岗位数从接口取，不在 HTML 里写死（2026-12-15 第二轮修）
  //   原来页面上写着"全库 149 个岗位"，而库早就涨到 191 了 ——
  //   这类写死的业务数字每抓一批新岗位就过期一次，还特别容易被当成"系统算错了"。
  const hint = document.getElementById('match-hint-count');
  if (hint) {
    const total = data.total_jobs;
    hint.textContent = total ? `全库 ${total} 个岗位` : '全库岗位';
  }

  if (!data.items || !data.items.length) {
    box.innerHTML = '<div class="panel"><div class="empty">没有可显示的结果。若开启了「显示被否决」仍为空，可能是岗位库还没有数据。</div></div>';
    return;
  }

  const groups = [
    ['pass', '通过（信息完整，已排序）'],
    ['confirm', '待确认（信息缺失，不能直接判否）'],
    ['reject', '否决（硬约束不满足）'],
  ];

  box.innerHTML = `
    <div class="summary-bar">
      <div class="summary-item pass"><div class="n">${counts.pass || 0}</div><div class="t">通过</div></div>
      <div class="summary-item confirm"><div class="n">${counts.confirm || 0}</div><div class="t">待确认</div></div>
      <div class="summary-item reject"><div class="n">${counts.reject || 0}</div><div class="t">否决</div></div>
      <div class="summary-item"><div class="n">${data.total_jobs || 0}</div><div class="t">已比对岗位</div></div>
    </div>
    <p class="hint">
      这里的「通过」比发现页的「达标」少，是两个口径：
      发现页只过<b>硬门槛</b>（学历/城市/性质/届别），这里还要过<b>技能缺口</b>。
      所以岗位可能过硬门槛、但技能差太远 —— 两边数字不同不是算错。
    </p>
    <div class="cmp-bar" id="cmp-bar" hidden>
      已选 <b id="cmp-count">0</b> 个岗位
      <button id="btn-cmp" class="small primary" disabled>至少选 2 个</button>
      <button id="btn-tailor-batch" class="small">批量定制简历</button>
      <button id="btn-cmp-clear" class="small">清空</button>
    </div>
    ${data.cached
      ? `<p class="hint">这组条件的结果来自缓存（${formatWhen(data.cached_at)}算的，${data.elapsed_ms || 0}ms 命中）。
           简历重解析或岗位库有变化会自动重算。
           <button class="link-btn" id="btn-match-force">重新匹配</button></p>`
      : ''}
    ${groups.map(([key, title]) => {
        const items = data.items.filter((i) => i.decision === key);
        if (!items.length) return '';
        const cards = items.map((i) => `
              <div class="match-card ${key}">
                <div class="match-head">
                  <input type="checkbox" class="cmp-check" data-cmp="${i.job_id}"
                         ${state.compare.has(String(i.job_id)) ? 'checked' : ''}
                         title="加入对比（最多 ${CMP_MAX} 个）">
                  <span class="match-title">${esc(i.title || '未命名岗位')}</span>
                  <span class="badge ${key === 'pass' ? 'ok' : key === 'reject' ? 'bad' : 'warn'}">${DECISION_LABEL[key]}</span>
                  ${i.company ? `<span class="item-meta">${esc(i.company)}</span>` : '<span class="item-meta">公司未标</span>'}
                  ${i.city ? `<span class="item-meta">${esc(i.city)}</span>` : ''}
                  ${i.salary_raw ? `<span class="item-meta">${esc(i.salary_raw)}</span>` : ''}
                  ${i.detail_level === 'digest'
                    ? '<span class="badge warn">仅摘要·技能匹配不可信</span>' : ''}
                  ${i.confidence != null
                    ? `<span class="badge" title="岗位字段缺失：${esc((i.info_missing || []).join('、') || '无')}">信息 ${Math.round(i.confidence * 100)}%</span>`
                    : ''}
                  ${i.score != null
                    ? `<span class="score" title="参考分：依据岗位有限的几项字段算出，不代表录用概率">${i.score} 分</span>`
                    : `<span class="item-meta">${esc(i.score_note || '信息不足，未评分')}</span>`}
                  ${i.skill_must_count
                    ? `<span class="item-meta" title="必备技能命中：结构化字段，与分数同源">技能 ${i.skill_hit_count || 0}/${i.skill_must_count}</span>`
                    : ''}
                </div>
                ${renderReasons(i.reasons, { limit: 4 })}
                ${(i.missed_skills || []).length
                  ? `<div class="item-meta" style="margin-top:6px">未覆盖的必备技能：<span class="missed">${esc(i.missed_skills.join('、'))}</span></div>`
                  : ''}
                <div class="jd-actions">
                  <button class="link-btn" data-jd="${i.job_id}" data-level="${esc(i.detail_level || 'unknown')}">
                    查看完整 JD${i.detail_level === 'digest' ? '（仅摘要）' : ''}
                  </button>
                  <span class="act-sep">·</span>
                  <button class="link-btn" data-tailor="${i.job_id}">按此岗位定制简历</button>
                  <span class="act-sep">·</span>
                  <button class="link-btn" data-workbench="${i.job_id}">工作台</button>
                </div>
                <div class="jd-body"></div>
                <div class="tailor-body"></div>
              </div>`).join('');

        // 否决项默认折叠：真实数据里否决常有十几二十条，全部展开会把
        // 「通过」挤到两屏之外，用户得先滚过一堆不相关的东西才能看到结果
        if (key === 'reject') {
          return `
          <div class="result-group">
            <details class="group-details">
              <summary class="group-title">${title} · ${items.length} 个（点击展开，含每条被卡的硬约束）</summary>
              ${cards}
            </details>
          </div>`;
        }
        return `
          <div class="result-group">
            <p class="group-title">${title}</p>
            ${cards}
          </div>`;
      }).join('')}`;

  // 缓存提示里的「重新匹配」是局部重算，不走顶部按钮，避免整页 loading
  const forceBtn = box.querySelector('#btn-match-force');
  if (forceBtn) forceBtn.addEventListener('click', () => runMatch(true));

  updateCmpBar();
}

/**
 * JD 展开用事件委托，不逐条绑监听：
 * 每次重新匹配都会整体重建 innerHTML，逐条绑的话监听会随旧节点一起丢掉。
 * 内容按需拉取 —— 一次匹配可能有几十个岗位，全量塞进首屏响应没意义。
 */
// 用户手动改过的字段不再被偏好覆盖
['match-internship', 'match-outsourcing', 'match-cities'].forEach((id) => {
  const el = document.getElementById(id);
  if (!el) return;
  el.addEventListener('change', () => { el.dataset.touched = '1'; });
});

document.getElementById('match-result').addEventListener('change', (ev) => {
  const cb = ev.target.closest('[data-cmp]');
  if (!cb) return;
  const id = String(cb.dataset.cmp);
  if (cb.checked) {
    if (state.compare.size >= CMP_MAX) {
      cb.checked = false;
      toast(`最多同时对比 ${CMP_MAX} 个岗位`, true);
      return;
    }
    state.compare.add(id);
  } else {
    state.compare.delete(id);
  }
  updateCmpBar();
});

document.getElementById('match-result').addEventListener('click', (ev) => {
  if (ev.target.closest('#btn-cmp')) {
    showCompare();
    return;
  }
  if (ev.target.closest('#btn-tailor-batch')) {
    startTailorBatch(ev.target.closest('#btn-tailor-batch'));
    return;
  }
  if (ev.target.closest('#btn-cmp-clear')) {
    state.compare.clear();
    document.querySelectorAll('[data-cmp]').forEach((cb) => { cb.checked = false; });
    updateCmpBar();
    const panel = document.getElementById('cmp-panel');
    if (panel) panel.innerHTML = '';
  }
});

/**
 * 批量定制：把勾选的岗位丢进后台队列，一次跑完。
 *
 * 为什么走队列而不是循环调单岗接口：
 *   单岗 40 秒，10 个就是 7 分钟。前端循环会因切页/刷新中断，
 *   而且用户看不到进度。后台任务能离开、能取消、能回来看结果。
 */
async function startTailorBatch(btn) {
  const resumeId = document.getElementById('match-resume').value;
  if (!resumeId) { toast('先选择一份简历', true); return; }
  const jobIds = [...state.compare].map((x) => Number(x)).filter((x) => x > 0);
  if (!jobIds.length) { toast('先勾选要定制的岗位', true); return; }

  await withLoading(btn, '入队中…', async () => {
    try {
      const task = await api('/api/tasks', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          type: 'tailor_batch',
          payload: { resume_id: Number(resumeId), job_ids: jobIds },
        }),
      });
      toast(`已入队：${jobIds.length} 个岗位，进度见「发现」页的任务列表`);
      // 任务面板在发现页；给个提示但不强制跳转 ——
      // 用户可能还想在匹配页继续挑下一批
      const box = document.getElementById('cmp-panel');
      if (box) {
        box.innerHTML = `<div class="panel"><p class="hint" style="margin:0">
          批量定制已入队（任务 #${task.id}，${jobIds.length} 个岗位）。
          约 ${jobIds.length} 分钟跑完，进度和结果在「发现 → 后台任务」里看。
        </p></div>`;
      }
    } catch (e) {
      toast(e.message, true);
    }
  });
}

document.getElementById('match-result').addEventListener('click', async (ev) => {
  const btn = ev.target.closest('[data-jd]');
  if (!btn) return;
  const card = btn.closest('.match-card');
  const body = card.querySelector('.jd-body');
  if (!body) return;

  if (body.classList.contains('open')) {
    body.classList.remove('open');
    btn.textContent = btn.dataset.label || '查看完整 JD';
    return;
  
}

  if (!body.dataset.loaded) {
    const original = btn.textContent;
    btn.dataset.label = original;
    btn.disabled = true;
    btn.textContent = '读取中…';
    try {
      const detail = await api(`/api/jobs/${btn.dataset.jd}`);
      const level = detail.detail_level || btn.dataset.level || 'unknown';
      const levelText = { full: '完整 JD', digest: '仅列表摘要', unknown: '未知' }[level] || '未知';
      const p = detail.profile || {};
      const chips = (list) => (list || []).map((s) => `<span class="skill-chip">${esc(s)}</span>`).join('');
      body.innerHTML = `
        <div class="jd-meta">
          <span class="badge ${level === 'full' ? 'ok' : 'warn'}">${esc(levelText)}</span>
          ${detail.url
            ? `<a class="jd-link" href="${esc(detail.url)}" target="_blank" rel="noreferrer">在原网站打开 ↗</a>`
            : '<span class="item-meta">手动粘贴的岗位，没有原始链接</span>'}
        </div>
        ${(p.must_have_skills || []).length
          ? `<div class="jd-skills"><span class="skill-label">必备</span>${chips(p.must_have_skills)}</div>`
          : ''}
        ${(p.nice_to_have_skills || []).length
          ? `<div class="jd-skills"><span class="skill-label">加分</span>${chips(p.nice_to_have_skills)}</div>`
          : ''}
        <pre class="jd-text">${esc(detail.raw_text || '（没有保存 JD 原文）')}</pre>
      `;
      body.dataset.loaded = '1';
      btn.textContent = '收起 JD';
    } catch (e) {
      toast(e.message, true);
      btn.textContent = original;
    } finally {
      btn.disabled = false;
    }
  } else {
    btn.textContent = '收起 JD';
  }
  body.classList.add('open');
});

/** 放宽探索：把"全部被否"变成"差在哪、放宽哪一条能通" */
document.getElementById('btn-relax').addEventListener('click', async (ev) => {
  const resumeId = document.getElementById('match-resume').value;
  if (!resumeId) { toast('先选择一份已解析的简历', true); return; }

  await withLoading(ev.currentTarget, '计算中…', async () => {
    setStatus('match-status', '正在算放宽后的结果…', 'busy');
    try {
      const params = new URLSearchParams({
        accept_relocation: document.getElementById('match-relocation').checked,
        accept_outsourcing: document.getElementById('match-outsourcing').checked,
        accept_internship: document.getElementById('match-internship').checked,
        target_cities: document.getElementById('match-cities').value.trim(),
      });
      const data = await api(`/api/resumes/${resumeId}/relaxations?${params}`, { method: 'POST' });
      renderRelaxations(data);
      setStatus('match-status', '放宽方案已生成', 'done');
    } catch (e) {
      setStatus('match-status', e.message, 'error');
    }
  });
});

function renderRelaxations(data) {
  const box = document.getElementById('relax-result');
  const base = data.base || {};
  const advice = String(data.advice || '').split('\n').map((x) => x.trim()).filter(Boolean);
  const variants = data.variants || [];

  box.innerHTML = `
    <div class="panel">
      <div class="panel-head">
        <h2>放宽约束后</h2>
        <span class="count">当前：通过 ${base.pass || 0} · 待确认 ${base.confirm || 0} · 否决 ${base.reject || 0}</span>
      </div>
      ${advice.length
        ? `<div class="sg-block"><span class="label">建议</span>${advice.map((a) => `<div>${esc(a)}</div>`).join('')}</div>`
        : ''}
      <div class="list">
        ${variants.map((v) => `
          <div class="item">
            <div class="item-row">
              <div class="item-main">
                <div class="item-title">
                  <span>${esc(v.label)}</span>
                  <span class="badge ${v.pass_count > (base.pass || 0) ? 'ok' : ''}">通过 ${base.pass || 0} → ${v.pass_count}</span>
                  <span class="badge">新增可投 ${v.opened_total}</span>
                </div>
                ${(v.opened || []).length
                  ? `<ul class="reason-list">${v.opened.map((o) => `
                      <li>${esc(o.title)}（${esc(o.city || '城市未标')}，${o.score} 分）— 原先卡在：${esc((o.was_blocked_by || []).join('；') || '未记录')}</li>`).join('')}</ul>`
                  : '<div class="item-meta">放宽这一项没有变化 —— 它不是瓶颈</div>'}
              </div>
            </div>
          </div>`).join('')}
      </div>
      <p class="hint">放宽只是给你一张"如果……会怎样"的地图，正式匹配仍按原规则否决。</p>
    </div>`;
}

async function runMatch(force) {
  const resumeId = document.getElementById('match-resume').value;
  if (!resumeId) { toast('先选择一份已解析的简历', true); return; }
  const btn = document.getElementById('btn-match');

  await withLoading(btn, '匹配中…', async () => {
    setStatus('match-status', force ? '按当前条件重新计算…' : '过滤与排序中…', 'busy');
    try {
      const params = new URLSearchParams({
        include_rejected: document.getElementById('match-rejected').checked,
        accept_relocation: document.getElementById('match-relocation').checked,
        accept_outsourcing: document.getElementById('match-outsourcing').checked,
        accept_internship: document.getElementById('match-internship').checked,
        target_cities: document.getElementById('match-cities').value.trim(),
      });
      if (force) params.set('force', 'true');
      const data = await api(`/api/resumes/${resumeId}/matches?${params}`);
      const how = data.cached
        ? `命中缓存 · ${formatWhen(data.cached_at)}算的`
        : `实算 ${((data.elapsed_ms || 0) / 1000).toFixed(1)}s`;
      setStatus('match-status', `已比对 ${data.total_jobs} 个岗位 · ${how}`, 'done');
      // 有结果了就把引导块收起来，别让它占着视线
      const emptyBox = document.getElementById('match-empty');
      if (emptyBox) emptyBox.style.display = 'none';
      renderMatches(data);
      loadAdvice(resumeId);
    } catch (e) {
      setStatus('match-status', e.message, 'error');
    }
  });
}

/* ---------- 搜索策略：把否决模式翻译成「该搜什么」 ---------- */

// 为什么放在匹配页而不是单独一页：
// 它的全部结论都建立在"刚跑出来的这批结果"上，换个页面看会失去上下文。
// 没有匹配记录时静默不占屏（接口会返回 409）。
async function loadAdvice(resumeId) {
  const box = document.getElementById('advice-box');
  if (!box) return;
  if (!resumeId) {
    box.innerHTML = '';
    return;
  }
  try {
    const d = await api(`/api/advice/search-strategy?resume_id=${resumeId}`);
    renderAdvice(box, d);
  } catch {
    box.innerHTML = '';
  }
}

function renderAdvice(box, d) {
  const diag = d.diagnosis || {};
  const terms = d.search_terms || [];
  const fill = d.fill_resume || [];
  const miss = d.change_direction || [];
  const trap = d.title_trap || {};
  // 否决原因分布：这是"为什么这么多岗位投不进去"的直接答案，
  // 原来后端一直在返回但前端没展示（2026-12-15 契约测试发现的）
  const rejectByRule = d.reject_by_rule || [];

  // 四块内容用 2×2 网格排：原来是纵向堆 4 段纯文字，
  // 每段只有一个小标题，扫读时要一行行找"哪块是搜索词、哪块是缺口"。
  // 网格让四类建议在视觉上并列，一眼能定位。
  const cell = (title, body, tone = '') => `
    <div class="advice-cell ${tone}">
      <div class="advice-cell-title">${title}</div>
      ${body}
    </div>`;

  const cells = [];

  if (terms.length) {
    // common_terms 是"通过岗位标题里反复出现的词"，搜索词就是从它推出来的。
    // 一起展示，用户才能判断"这个词是我想要的吗"（2026-12-15 契约测试发现未展示）
    const common = d.common_terms || [];
    cells.push(cell('建议搜索词', `
      <p class="advice-note">点一下复制，去招聘网站搜</p>
      <div class="advice-chips">
        ${terms.map((t) =>
          `<button class="plan-chip" data-copy="${esc(t.term)}" title="${esc(t.why)}">${esc(t.term)} ⧉</button>`
        ).join('')}
      </div>
      ${common.length
        ? `<p class="advice-note">依据：通过岗位标题里反复出现的 ${common.map((c) => `「${esc(c)}」`).join('')}</p>`
        : ''}`, 'wide'));
  }

  if (trap.count) {
    cells.push(cell('要避开的标题词', `
      <div class="advice-words">${(trap.words || []).map((w) =>
        `<span class="chip chip-avoid">${esc(w)}</span>`).join('')}</div>
      <p class="advice-note">${trap.count} 个被否决的岗位标题里带这些词</p>`, 'warn'));
  }

  if (fill.length) {
    cells.push(cell('会但没写', `
      <ul class="advice-list">${fill.map((x) =>
        `<li><b>${esc(x.skill)}</b><span>简历里有 ${esc(
          (x.related || []).map((r) => r.name).join('、'))}</span></li>`
      ).join('')}</ul>
      <p class="advice-note">改简历就能改善匹配分</p>`, 'ok'));
  }

  if (miss.length) {
    cells.push(cell('够不着的', `
      <div class="advice-words">${miss.map((x) =>
        `<span class="chip">${esc(x.skill)}</span>`).join('')}</div>
      <p class="advice-note">补技能，或避开要求这些的岗位</p>`, 'danger'));
  }

  // 否决原因分布（2026-12-15 加）
  //   「156 个被否决」是个吓人的数字，但真正有用的信息是**卡在哪**。
  //   实测这批：城市 124 / 必备技能 63 / 学历 6 / 性质 2 ——
  //   一眼就能看出"主要卡在城市设置，不是能力不行"，比笼统的"方向偏了"具体得多。
  if (rejectByRule.length) {
    const totalRejected = rejectByRule.reduce((n, r) => n + (r.count || 0), 0);
    cells.push(cell('被否决的原因', `
      <ul class="advice-list">${rejectByRule.map((r) =>
        `<li><b>${esc(r.label || r.rule)}</b><span>${r.count} 次</span></li>`
      ).join('')}</ul>
      <p class="advice-note">${totalRejected} 次否决，按原因分类（一个岗位可能卡多条）</p>`));
  }

  box.innerHTML = `
    <div class="panel advice-panel ${/解决不了|方向不对/.test(diag.verdict || '') ? 'warn' : ''}">
      <div class="panel-head">
        <h2>搜索策略</h2>
        <span class="badge ${/解决不了|方向不对/.test(diag.verdict || '') ? 'warn' : 'info'}">${esc(diag.verdict || '')}</span>
      </div>
      <p class="advice-reason">${esc(diag.reason || '')}</p>
      ${cells.length ? `<div class="advice-grid">${cells.join('')}</div>` : ''}
    </div>`;

  box.querySelectorAll('[data-copy]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(btn.dataset.copy);
        toast(`已复制「${btn.dataset.copy}」，去招聘网站搜一下`);
      } catch {
        toast('复制失败，请手动选中', true);
      }
    });
  });
}

document.getElementById('btn-match').addEventListener('click', () => runMatch(false));

// 换简历时同步刷新策略：不同简历的否决模式完全不同，留着上一份的建议会误导
const matchResumeSel = document.getElementById('match-resume');
if (matchResumeSel) {
  matchResumeSel.addEventListener('change', () => loadAdvice(matchResumeSel.value));
}

/* ---------- 建议 ---------- */

const CATEGORY_LABEL = {
  resume_defect: '简历硬伤',
  jd_gap: '岗位要求缺证据',
  nice_gap: '加分项未体现',
};
const SEVERITY_LABEL = { high: '高', medium: '中', low: '低' };

/** 相对时间，用于标注"这份结果是什么时候算的" */
function formatWhen(iso) {
  if (!iso) return '上次';
  const t = new Date(iso).getTime();
  if (!Number.isFinite(t)) return '上次';
  const diff = (Date.now() - t) / 1000;
  if (diff < 60) return '刚刚';
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return new Date(t).toLocaleDateString('zh-CN');
}

function renderReview(data, resumeId, jobId, fromCache) {
  // 有结果了就把引导卡收起来 —— 它只在"还没跑过"时有意义
  const intro = document.getElementById('review-empty');
  if (intro) intro.hidden = true;
  const box = document.getElementById('review-result');
  if (!data.items || !data.items.length) {
    box.innerHTML = '<div class="panel"><div class="empty">没有产出建议。</div></div>';
    return;
  }

  // 只有定向模式才有岗位可改，也才有必要生成文件
  const canTailor = data.mode === 'targeted' && jobId && resumeId;
  // 刚算出来的显示轮次与耗时；从库里读回来的只能显示生成时间
  const meta = data.elapsed_s != null
    ? `${data.rounds} 轮 · 耗时 ${data.elapsed_s}s`
    : `${formatWhen(data.created_at)}生成`;

  box.innerHTML = `
    <div class="result-head">
      <div class="result-title">
        ${data.total} 条建议
        <span class="count">${meta}${data.flagged ? ` · ${data.flagged} 条未通过事实校验` : ''}</span>
      </div>
      <p class="hint">${data.mode === 'targeted'
        ? '定向改写：针对所选岗位。'
        : '普适体检：不针对具体岗位。'}标黄的条目其改写示例未通过事实校验，已如实保留原样。</p>
      ${fromCache ? '<p class="hint">这是上次生成的结果，没有重新调用模型。要更新点「重新生成」。</p>' : ''}
      ${canTailor ? `
        <div class="row wrap" style="margin-top:10px">
          <button class="primary" id="btn-review-tailor">按建议生成 Word 简历</button>
          <span class="hint" style="margin:0 0 0 10px">只自动应用「有原文依据」的措辞改动；时间线矛盾、项目名不一致这类必须你自己确认事实，程序不会替你改。</span>
        </div>` : ''}
    </div>
    ${data.items.map((s) => `
        <div class="suggestion ${s.fact_status === 'passed' ? 'passed' : 'flagged'}">
          <div class="sg-head">
            <span class="badge info">${CATEGORY_LABEL[s.category] || s.category}</span>
            <span class="badge ${s.severity === 'high' ? 'bad' : s.severity === 'medium' ? 'warn' : ''}">${SEVERITY_LABEL[s.severity] || s.severity}</span>
            <span class="item-meta">${esc(s.anchor || '')}</span>
            ${s.fact_status !== 'passed' ? '<span class="badge warn">未通过事实校验</span>' : ''}
          </div>
          <p class="sg-problem">${esc(s.problem)}</p>
          ${s.direction ? `<div class="sg-block"><span class="label">改写方向</span>${esc(s.direction)}</div>` : ''}
          ${s.example ? `<div class="sg-block"><span class="label">改写示例</span>${esc(s.example)}</div>` : ''}
          ${s.jd_requirement ? `<div class="sg-block"><span class="label">对应岗位要求</span>${esc(s.jd_requirement)}</div>` : ''}
          ${s.fact_issue ? `<div class="sg-block issue"><span class="label">未通过原因</span>${esc(s.fact_issue)}</div>` : ''}
        </div>`).join('')}
    <div id="review-tailor-box"></div>`;

  if (canTailor) {
    const btn = box.querySelector('#btn-review-tailor');
    const target = box.querySelector('#review-tailor-box');
    // 把上面这些诊断原样交给改写环节：不然用户看完 7 条问题点生成，
    // 实际改的却是另一套逻辑，两边对不上
    const hints = data.items.map((s) => {
      const where = s.anchor ? `【${s.anchor}】` : '';
      return `${where}${s.problem}${s.direction ? ' → ' + s.direction : ''}`;
    });
    btn.addEventListener('click', () => runReviewTailor(btn, target, resumeId, jobId, hints));
  }
}

/** 在建议面板里直接把改动落到文件上，免去"回匹配列表再找那个按钮" */
async function runReviewTailor(btn, box, resumeId, jobId, hints) {
  btn.disabled = true;
  const label = btn.textContent;
  btn.textContent = '生成中…';
  box.innerHTML = '<div class="tailor-loading">正在把改动写进 Word，约 20–150 秒（模型网关较慢时）…</div>';
  try {
    const data = await api(`/api/resumes/${resumeId}/tailor/${jobId}`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ hints: hints || [] }),
    });
    renderTailor(box, { ...data, hintTotal: (hints || []).length });
    if (data.accepted > 0) toast(`已生成定制版：${data.accepted} 处改动`);
    else toast(data.note || '未做改动，已按原文输出一份 Word');
  } catch (e) {
    box.innerHTML = `<div class="tailor-empty" style="color:var(--danger)">${esc(e.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = label;
  }
}

/**
 * 打开页面或换简历/岗位时，先看库里有没有上次的结果。
 * 一次生成 20–40 秒、约 ¥0.03，用户切来切去不该每次都重算。
 */
async function loadLatestReview() {
  const resumeId = document.getElementById('review-resume').value;
  const jobId = document.getElementById('review-job').value;
  const box = document.getElementById('review-result');
  const btn = document.getElementById('btn-review');

  if (!resumeId) {
    box.innerHTML = '';
    setStatus('review-status', '', '');
    btn.textContent = '生成建议';
    return;
  }

  try {
    const qs = jobId ? `?job_id=${jobId}` : '';
    const data = await api(`/api/resumes/${resumeId}/review/latest${qs}`);
    if (!data.exists) {
      box.innerHTML = '';
      setStatus('review-status', '这份简历还没生成过建议', '');
      btn.textContent = '生成建议';
      return;
    }
    if (data.stale) {
      // 简历重新解析过，旧建议指向的段落可能已经不存在了
      box.innerHTML = '';
      setStatus('review-status', '简历重新解析过，上次的建议已失效，需要重新生成', '');
      btn.textContent = '重新生成';
      return;
    }
    setStatus('review-status', `显示${formatWhen(data.created_at)}的结果，共 ${data.total} 条`, 'done');
    btn.textContent = '重新生成';
    renderReview(data, resumeId, jobId, true);
  } catch {
    // 读历史失败不该挡住主流程，静默即可
  }
}

document.getElementById('review-resume').addEventListener('change', loadLatestReview);
document.getElementById('review-job').addEventListener('change', loadLatestReview);

document.getElementById('btn-review').addEventListener('click', async (ev) => {
  const resumeId = document.getElementById('review-resume').value;
  if (!resumeId) { toast('先选择一份已解析的简历', true); return; }

  await withLoading(ev.currentTarget, '生成中…', async () => {
    setStatus('review-status', '生成建议并逐条核查事实，约 20–150 秒（模型网关较慢时）…', 'busy');
    try {
      const jobId = document.getElementById('review-job').value;
      const url = `/api/resumes/${resumeId}/review` + (jobId ? `?job_id=${jobId}` : '');
      const data = await api(url, { method: 'POST' });
      setStatus('review-status', `完成：${data.total} 条，耗时 ${data.elapsed_s}s`, 'done');
      ev.currentTarget.textContent = '重新生成';
      // 把 resumeId / jobId 传下去：定向模式下要能就地生成 Word，
      // 否则用户只能回匹配列表再找「按此岗位定制简历」那个按钮
      renderReview(data, resumeId, jobId, false);
    } catch (e) {
      setStatus('review-status', e.message, 'error');
    }
  });
});

/* ---------- 工作台：一个岗位的所有动作都在这一页 ---------- */

// 曾经这里是六个投递状态（候选/已投/沟通中/面试/Offer/不合适）。
// 实测一次都没被手动点过 —— 招聘平台自带投递记录，手动维护状态是纯负担。
// 现在只保留"已投 / 未投"，其余信息（有没有回应）由聊天记录自动带出来。

function fillWorkbenchSelects() {
  const jobSel = document.getElementById('wb-job');
  const resumeSel = document.getElementById('wb-resume');
  // 旧版 HTML（浏览器缓存）里没有工作台，这里必须提前退出。
  // 它在启动流程的 Promise.then 里被调用，抛错会变成未捕获的 Promise 异常，
  // 后面所有初始化（列表渲染）全部不执行 —— 用户看到的就是"数据全没有"
  if (!jobSel || !resumeSel) return;

  const prevJob = jobSel.value;
  jobSel.innerHTML = '<option value="">选择岗位</option>' +
    state.jobs.map((j) => `<option value="${j.id}">#${j.id} ${esc(j.title || '未命名')}</option>`).join('');
  if (prevJob) jobSel.value = prevJob;

  // 简历下拉：主简历排最前（后端已排序），没有显式设置时默认选第一份
  const prevResume = resumeSel.value;
  const usable = state.resumes.filter((r) => r.has_profile);
  resumeSel.innerHTML = usable.length
    ? usable.map((r) => `<option value="${r.id}">#${r.id} ${esc(r.file_name)}${r.is_default ? '（主）' : ''}</option>`).join('')
    : '<option value="0">（没有解析好的简历）</option>';
  if (prevResume && usable.some((r) => String(r.id) === prevResume)) resumeSel.value = prevResume;
}

async function loadWorkbench(jobId) {
  const body = document.getElementById('wb-body');
  const statusEl = document.getElementById('wb-status');
  const resumeSel = document.getElementById('wb-resume');
  const resumeId = Number(resumeSel.value) || null;

  statusEl.textContent = '加载中…';
  body.innerHTML = '<div class="panel"><div class="empty">加载中…</div></div>';
  try {
    const [job, matches, appRes, chatlogs, similar] = await Promise.all([
      api(`/api/jobs/${jobId}`),
      resumeId
        ? api(`/api/resumes/${resumeId}/matches?include_rejected=true&job_id=${jobId}`)
        : Promise.resolve(null),
      api(`/api/applications/by-job/${jobId}`),
      // 聊天记录按岗位关联：扩展同步时按标题匹配到了才有
      api(`/api/chat-logs?job_id=${jobId}`).catch(() => ({ items: [] })),
      // 同类岗位：标题向量找相似，带上它们各自的投递结果。
      // 这是全系统唯一能拿出的"同类经验"证据 —— 比一个算出来的分数更能改变决定
      api(`/api/workbench/similar/${jobId}?limit=3`).catch(() => null),
    ]);

    // 下一步建议：规则算的，秒回。传当前状态过去而不是让后端再查一遍，
    // 避免为了一个提示再跑一次匹配
    const matchItem = (matches && matches.items && matches.items[0]) || null;
    const chatItems = (chatlogs && chatlogs.items) || [];
    let nextStep = null;
    try {
      nextStep = await api('/api/workbench/next-step', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          job_id: jobId,
          match_decision: matchItem ? matchItem.decision : 'none',
          missed_skills: (matchItem && matchItem.missed_skills) || [],
          app_status: appRes.exists ? appRes.status : 'none',
          last_role: chatItems.length ? chatItems[chatItems.length - 1].role : null,
          chat_count: chatItems.length,
        }),
      });
    } catch { /* 建议算不出来不影响工作台其他部分 */ }

    statusEl.textContent = '';
    renderWorkbench(jobId, job, matches, appRes, chatlogs, nextStep, similar);
    loadPrepCard(jobId, resumeId);
  } catch (e) {
    statusEl.textContent = e.message;
    body.innerHTML = '';
  }
}

async function loadPrepCard(jobId, resumeId) {
  const body = document.getElementById('wb-body');
  if (!body) return;
  try {
    const d = await api(`/api/workbench/prep-card?job_id=${jobId}${resumeId ? '&resume_id=' + resumeId : ''}`);
    let why = null;
    try { why = await api(`/api/autopilot/agent/why/${jobId}${resumeId ? '?resume_id=' + resumeId : ''}`); } catch (e) { /* 解释失败不影响确认卡 */ }
    const old = document.getElementById('wb-prep-card'); if (old) old.remove();
    const div = document.createElement('div'); div.className = 'panel'; div.id = 'wb-prep-card';
    const t = d.tailored || {};
    const actions = t.exists
      ? `<a class="btn" href="${esc(t.file_url)}" target="_blank" rel="noopener">下载定制简历</a> <span class="hint">已生成，下载后由你本人确认是否上传平台</span>`
      : (t.create_url ? `<button class="primary" data-wb-tailor="1">生成定制简历</button> <span class="hint">只生成 Word，不自动上传平台；可能需 20–150 秒</span>` : '<span class="hint">没有可用简历</span>');
    const warn = (d.warnings || []).length ? `<div class="hint" style="color:var(--warn)">注意：${esc(d.warnings.join('；'))}</div>` : '';
    const structBtn = t.create_url ? ' <button class="ghost" data-wb-structured="1">生成结构化版（HTML/PDF/Word）</button> <button class="ghost" data-model-export="1">导出 JSON 母版</button> <button class="ghost" data-model-import-btn="1">导入 JSON 母版</button><input type="file" data-model-import accept=".json,application/json" hidden> <button class="ghost" data-pdf-patch="1">PDF 短文本补丁</button>' : '';
    const whyHtml = why && why.observation ? `<div class="hint" style="margin:4px 0">为什么推荐/没投：${esc(why.observation)}</div>` : '';
    div.innerHTML = `<h3>投递前确认卡</h3><p>${esc(d.summary || '')}</p>${whyHtml}${warn}
      <div class="row wrap" style="gap:8px;align-items:center">${actions}${structBtn}</div>
      <div id="wb-structured-result" class="hint" style="margin-top:8px"></div>
      <p class="hint" style="margin-top:8px">${esc(d.note || '')}</p>`;
    const btn = div.querySelector('[data-wb-tailor]');
    if (btn) btn.onclick = async () => {
      btn.disabled = true; btn.textContent = '生成中…（20–150 秒）';
      try { await api(t.create_url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ hints: [] }) }); await loadWorkbench(jobId); }
      catch (e) { alert('生成失败：' + e.message); btn.disabled = false; btn.textContent = '生成定制简历'; }
    };
    const me = div.querySelector('[data-model-export]');
    if (me) me.onclick = async () => {
      try {
        const r = await api(`/api/resumes/${d.resume_id}/structured-model`);
        const blob = new Blob([JSON.stringify(r, null, 2)], { type: 'application/json' });
        const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = `resume${d.resume_id}-structured-model.json`; a.click();
        setTimeout(() => URL.revokeObjectURL(a.href), 2000);
      } catch (e) { alert('导出失败：' + e.message); }
    };
    const mib = div.querySelector('[data-model-import-btn]'), mif = div.querySelector('[data-model-import]');
    if (mib && mif) {
      mib.onclick = () => mif.click();
      mif.onchange = async () => {
        const f = mif.files && mif.files[0]; if (!f) return;
        try {
          const txt = await f.text(); const data = JSON.parse(txt);
          await api(`/api/resumes/${d.resume_id}/structured-model`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ model: data.model || data }) });
          alert('已导入 JSON 母版；以后生成结构化版会使用它，可随时导出/重置换回画像。');
        } catch (e) { alert('导入失败：' + e.message); }
        mif.value = '';
      };
    }
    const pp = div.querySelector('[data-pdf-patch]');
    if (pp) pp.onclick = async () => {
      const oldText = prompt('输入 PDF 原文中要替换的短文本（必须能在文本层精确找到）');
      if (!oldText) return;
      const newText = prompt('替换为（建议不长于原文；超宽会被拒绝，不会重排）');
      if (!newText) return;
      const box = div.querySelector('#wb-structured-result'); box.textContent = 'PDF 补丁处理中…';
      try {
        const r = await api(`/api/resumes/${d.resume_id}/pdf-patch/${jobId}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ replacements: [{ old: oldText, new: newText }] }) });
        const link = r.pdf_url ? ` <a href="${esc(r.pdf_url)}" target="_blank" rel="noopener">下载补丁 PDF</a>` : '';
        box.innerHTML = `<b>PDF 补丁结果</b>：应用 ${(r.applied || []).length} 处，跳过 ${(r.skipped || []).length} 处${link}<br><span class="hint">${esc((r.skipped || []).map(x => x.reason).join('；') || r.note || '')}</span>`;
      } catch (e) { box.textContent = 'PDF 补丁失败：' + e.message; }
    };
    const sb = div.querySelector('[data-wb-structured]');
    if (sb) sb.onclick = async () => {
      const box = div.querySelector('#wb-structured-result');
      sb.disabled = true; sb.textContent = '结构化生成中…（20–150 秒）'; box.textContent = '';
      try {
        const r = await api(`/api/resumes/${d.resume_id}/structured/${jobId}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ use_llm: true, hints: [] }) });
        const links = [r.files && r.files.html_url ? `<a href="${esc(r.files.html_url)}" target="_blank" rel="noopener">预览 HTML</a>` : '',
          r.files && r.files.pdf_url ? `<a href="${esc(r.files.pdf_url)}" target="_blank" rel="noopener">下载 PDF</a>` : '',
          r.files && r.files.docx_url ? `<a href="${esc(r.files.docx_url)}" target="_blank" rel="noopener">下载 Word</a>` : ''].filter(Boolean).join(' · ');
        box.innerHTML = `<b>结构化版已生成</b>（模板重排，不是原版式；改动采纳 ${(r.changes || []).length} 条，拒绝 ${(r.rejected || []).length} 条，PDF：${esc(r.pdf_via || '')}）<br>${links}`;
        sb.disabled = false; sb.textContent = '重新生成结构化版';
      } catch (e) { box.textContent = '结构化生成失败：' + e.message; sb.disabled = false; sb.textContent = '生成结构化版（HTML/PDF/Word）'; }
    };
    body.appendChild(div);
  } catch (e) { /* 确认卡失败不影响工作台主内容 */ }
}

const GAP_STATUS_LABEL = { can_explain: '能讲清', used_shallow: '用过但不深', never: '没接触', none: '未评' };
const GAP_TAG_LABEL = { '基础': '基础', '进阶': '进阶', '深入': '深入' };

function renderGapExpand(d) {
  const groups = (d.skills || []).map((s) => {
    const items = (s.items || []).map((it) => {
      const cur = it.status || 'none';
      return `
      <div class="item" style="padding:6px 0;border-bottom:1px dashed var(--line)">
        <div class="item-meta">${esc(it.text)} <span class="badge ${it.tag === '基础' ? 'ok' : it.tag === '深入' ? 'warn' : ''}">${esc(it.tag || '')}</span></div>
        <select data-gap-item="${esc(it.item_hash || '')}" data-gap-text="${esc(it.text)}" data-gap-skill="${esc(s.norm || '')}"
                style="margin-top:4px;max-width:220px">
          ${['none', 'never', 'used_shallow', 'can_explain'].map((v) =>
            `<option value="${v}" ${cur === v ? 'selected' : ''}>${GAP_STATUS_LABEL[v]}</option>`).join('')}
        </select>
      </div>`;
    }).join('');
    return `<div style="margin-top:10px"><strong>${esc(s.skill)}</strong>${s.expanded ? '' : ' <span class="item-meta">（未展开）</span>'}${items}</div>`;
  }).join('');
  const truncNote = d.truncated ? '<div class="item-meta missed">必备技能较多，只展开了前 8 项 —— 先把最重要的吃透。</div>' : '';
  const savedNote = (d.skills || []).some((s) => (s.items || []).some((it) => it.status))
    ? '<div class="item-meta ok-text">已恢复你上次的自评。</div>' : '';
  // digest 岗（列表页摘要）没有技能清单是常态：给下一步而不是干巴巴一句话
  const emptyGap = d.detail_level === 'digest'
    ? '<div class="empty">这是列表页摘要，还没抓到完整 JD，所以看不到技能要求。点上方「原站链接」打开详情页，浏览器扩展会自动补全；或把 JD 粘贴进「岗位」页。</div>'
    : '<div class="empty">这个岗位没有列出必备技能。</div>';
  return `
    <p class="hint">${esc(d.disclaimer || '')}</p>
    ${savedNote}${truncNote}
    ${groups || emptyGap}
    <div class="row" style="margin-top:10px">
      <button class="small primary" data-gap-save="${d.resume_id}">保存自评</button>
      <span class="item-meta">自评只保存在本机，用来排「学习优先级」</span>
    </div>`;
}

function bindGapSave(box, resumeId) {
  const btn = box.querySelector('[data-gap-save]');
  if (!btn) return;
  btn.addEventListener('click', async () => {
    const rows = [...box.querySelectorAll('select[data-gap-item]')]
      .map((sel) => ({
        item: sel.dataset.gapText,
        skill: sel.dataset.gapSkill,
        item_hash: sel.dataset.gapItem,
        status: sel.value,
      }))
      .filter((r) => r.status !== 'none' && r.item_hash);
    if (!rows.length) { toast('先选至少一条自评'); return; }
    await withLoading(btn, '保存中…', async () => {
      const d = await api('/api/gap/assess', {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ resume_id: Number(resumeId) || 0, rows }),
      });
      toast(`已保存 ${d.saved} 条自评`);
    });
  });
}

function loadGapPriority() {
  const box = document.getElementById('gap-priority-box');
  if (!box) return;
  loadMemoryPanel();
  api('/api/gap/priority').then((d) => {
    const acts = (d.interview_actions || []).map((a) => `<div class="gap-row"><span class="gap-dot partial"></span><div class="gap-body"><div class="gap-item">${esc(a.item)}</div><div class="gap-meta">面试复盘${a.job_title ? ' · ' + esc(a.job_title) : ''}</div></div></div>`).join('');
    const actHtml = acts ? `<div class="panel" style="margin-bottom:10px"><h4>来自面试复盘的下一步</h4>${acts}</div>` : '';
    if (!d.items || !d.items.length) {
      box.innerHTML = actHtml + '<div class="empty">还没有可排的条目：先在工作台「展开为具体能力」里自评几条。</div>';
      return;
    }
    box.innerHTML = actHtml + d.items.map((it) => `
      <div class="gap-row">
        <span class="gap-dot ${it.status === 'never' ? 'never' : 'partial'}"></span>
        <div class="gap-body">
          <div class="gap-item">${esc(it.item)}</div>
          <div class="gap-meta">${esc(it.skill)}${it.sample_jobs && it.sample_jobs.length
            ? ` · ${esc(it.sample_jobs.slice(0, 2).join('、'))}${it.sample_jobs.length > 2 ? ' 等' : ''}`
            : ''}</div>
        </div>
        <div class="gap-count"><b>${it.jobs_n}</b><span>岗</span></div>
      </div>`).join('');
  }).catch((e) => {
    box.innerHTML = `<div class="empty">${esc(e.message || '加载失败')}</div>`;
  });
}
async function loadMemoryPanel() {
  const box = document.getElementById('memory-box');
  if (!box) return;
  try {
    const d = await api('/api/memory/overview');
    const prof = Object.entries(d.profile || {}).map(([k, v]) => `<span class="badge">${esc(k)}: ${esc(typeof v === 'number' || typeof v === 'boolean' ? String(v) : JSON.stringify(v))}</span>`).join(' ') || '<span class="hint">暂无画像偏好</span>';
    const eps = (d.episodes || []).map((e) => `<div class="item" style="padding:8px 0;border-bottom:1px dashed var(--line)"><div><b>${esc(e.topic || '未命名')}</b> <span class="item-meta">${esc(formatWhen(e.created_at) || '')} · 命中 ${e.hit_count || 0}</span></div><div class="item-meta">${esc(e.summary || '')}</div><button class="link-btn" data-del-ep="${e.id}">删除</button></div>`).join('') || '<div class="empty">暂无情节记忆</div>';
    box.innerHTML = `<div style="margin-bottom:8px"><b>画像已记住：</b> ${prof}</div>${eps}`;
    box.querySelectorAll('[data-del-ep]').forEach((b) => { b.onclick = async () => { if (!confirm('删除这条情节记忆？')) return; try { await api('/api/memory/episodes/' + b.dataset.delEp, { method: 'DELETE' }); await loadMemoryPanel(); } catch (e) { alert('删除失败：' + e.message); } }; });
  } catch (e) { box.innerHTML = `<div class="empty">${esc(e.message || '加载失败')}</div>`; }
}

function renderWorkbench(jobId, job, matches, appRes, chatlogs, nextStep, similar) {
  const body = document.getElementById('wb-body');
  const profile = (job && job.profile) || {};
  const basic = profile.basic || {};
  const meta = [
    profile.company || '',
    profile.city || '',
    job && job.salary,
    basic.edu_level ? `${basic.edu_level}${basic.edu_fulltime_required === false ? '' : ''}` : '',
  ].filter(Boolean).join(' · ');

  // 匹配结论：选了简历才有；没匹配结果是"还没算过"而不是"不匹配"
  const match = matches && matches.items.length ? matches.items[0] : null;
  const matchHtml = !matches
    ? '<div class="empty">先在上面选一份简历，才能看这份岗位跟你的匹配结论。</div>'
    : !match
      ? '<div class="empty">没有匹配结论 —— 该岗位可能缺少画像或被过滤。可到「匹配」页点开始。</div>'
      : `
        <div class="match-head">
          <span class="badge ${match.decision === 'pass' ? 'ok' : match.decision === 'reject' ? 'bad' : 'warn'}">${DECISION_LABEL[match.decision] || match.decision}</span>
          ${match.score != null ? `<span class="score">${match.score} 分</span>` : ''}
          ${matches.cached ? '<span class="item-meta">（缓存结论）</span>' : ''}
        </div>
        ${renderReasons(match.reasons, { limit: 6 })}
        ${(match.missed_skills || []).length
          ? `<div class="item-meta" style="margin-top:6px">未覆盖的必备技能：<span class="missed">${esc(match.missed_skills.join('、'))}</span></div>`
          : ''}`;

  // 投递状态只留「未投 / 已投」两个。
  // 六态（沟通中/面试/offer/不合适）实测一次都没被手动点过 ——
  // 手动维护状态是纯负担，而招聘平台自带投递记录。
  // 系统真正需要知道的只有"投了没"，其余信息由聊天记录自动带出来。
  const applied = appRes.exists && appRes.status !== 'candidate';
  const appliedLabel = applied
    ? `已投 · ${formatWhen(appRes.updated_at) || formatWhen(appRes.created_at)}`
    : '';

  // 缺口：这是"事实"，不是推测。有就列出来，没有就说全cover了
  const missed = (match && match.missed_skills) || [];
  const gapHtml = !match
    ? '<span class="item-meta">还没有匹配结论，无法判断缺口</span>'
    : missed.length
      ? `缺 <span class="missed">${esc(missed.join('、'))}</span>`
      : '<span class="ok-text">必备技能已全部覆盖</span>';

  // 同类岗位：全系统唯一能拿出的"同类经验"证据
  const simItems = (similar && similar.items) || [];
  const simHtml = !similar
    ? '<div class="item-meta">相似岗位暂时算不出来（语义层未就绪）</div>'
    : similar.reason
      ? `<div class="item-meta">${esc(similar.reason)}</div>`
      : !simItems.length
        ? '<div class="item-meta">库里还没有方向相近的岗位可比</div>'
        : `<div class="item-meta">找到 ${similar.total} 个方向相近的岗位，你投了 ${similar.applied} 个${
            similar.replied ? `，其中 <b>${similar.replied} 个有回应</b>` : '，都还没有回应'
          }</div>
        <ul class="reason-list">${simItems
          .map(
            (s) =>
              // 列出判断依据而不是只给一个百分比：百分比对用户没有意义，
              // 而"共同技能 3 项"是他能自己去核对的
              `<li>${esc(s.title)}（${s.overlap > 0 ? `共同技能 ${s.overlap} 项` : '标题高度一致'}）${
                s.replied ? ' · <b>有回应</b>' : s.status && s.status !== 'candidate' ? ' · 已投' : ' · 未投'
              }</li>`,
          )
          .join('')}</ul>`;

  // 岗位头 + 下一步合成一块。
  // 原来分两个 panel：「下一步」那张卡片里 sec-title 写"下一步"、
  // 正文写"建议放弃" —— 层级是反的（真正的结论被当成了正文）。
  // 现在岗位名是第一层，结论是第二层（带状态色），理由是第三层。
  const urgencyCls = nextStep
    ? (nextStep.urgency === 'high' ? 'go' : nextStep.urgency === 'warn' ? 'warn' : 'muted')
    : '';
  body.innerHTML = `
    <div class="panel wb-head">
      <div class="wb-title-row">
        <div>
          <div class="wb-job-title">${esc((job.profile && job.profile.title) || '未命名岗位')}</div>
          <div class="item-meta">${esc(meta)}</div>
        </div>
        ${job.url ? `<a class="jd-link" href="${esc(job.url)}" target="_blank" rel="noreferrer">原站链接 ↗</a>` : ''}
      </div>
      ${nextStep ? `
      <div class="wb-next ${urgencyCls}">
        <span class="wb-next-label">下一步</span>
        <b>${esc(nextStep.action)}</b>
        <span>${esc(nextStep.reason)}</span>
      </div>` : ''}
    </div>
    <div class="panel">
      <div class="sec-title">匹配结论（简历 #${document.getElementById('wb-resume').value}）</div>
      ${matchHtml}
    </div>
    <div class="panel">
      <div class="sec-title">投递前判断</div>
      <div class="item-meta" style="margin-bottom:10px">技能缺口：${gapHtml}</div>
      ${match ? `<button class="small" data-gap-expand="${jobId}">展开为具体能力自查</button>
      <div id="wb-gap-detail" style="margin-top:10px"></div>` : ''}
      ${simHtml}
      <div class="row" style="margin-top:14px">
        ${applied
          ? `<span class="badge ok">${esc(appliedLabel)}</span>
             <button class="small" data-wb-applied="0">撤销</button>`
          : `<button class="small primary" data-wb-applied="1">标记为已投</button>
             <span class="item-meta">点一下就够了，不用维护状态</span>`}
      </div>
    </div>
    <div class="panel">
      <div class="sec-title">定制简历</div>
      <p class="hint">按这个岗位改写你选的简历并生成 Word。PDF 来源会先转成 Word 保版式，只改文字。</p>
      <button id="btn-wb-tailor" class="primary">生成定制版 Word（约 20–150 秒（模型网关较慢时））</button>
      <div id="wb-tailor-result" style="margin-top:10px"></div>
    </div>
    <div class="panel">
      <div class="sec-title">HR 沟通记录</div>
      ${(chatlogs.items || []).length
        ? `<ul class="reason-list">${(chatlogs.items || []).slice(-20).map((c) => `
            <li><b>${esc(c.role)}</b>：${esc(c.content.length > 120 ? c.content.slice(0, 120) + '…' : c.content)}</li>`).join('')}</ul>
           <p class="hint">由浏览器扩展自动同步，最后一次同步的整段对话都在这里。</p>`
        : '<div class="empty">还没有同步到这个岗位的聊天记录。在招聘网站的沟通页打开「帮我回复」面板，它会自动把最近消息同步过来。</div>'}
    </div>`;

  // 技术栈补漏：把缺口名词展开为可自查的具体能力（懒加载，结果只写局部容器）。
  // 自评三态落库后跨岗位复用 —— 条目文本不变，同一能力换个岗位不再重新评
  body.querySelectorAll('[data-gap-expand]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const jobId = Number(btn.dataset.gapExpand) || 0;
      const resumeId = Number(document.getElementById('wb-resume').value) || 0;
      const box = document.getElementById('wb-gap-detail');
      if (!jobId || !resumeId || !box) return;
      if (box.dataset.loaded === '1') { box.classList.toggle('hidden'); return; }
      await withLoading(btn, '展开中…', async () => {
        try {
          const d = await api('/api/gap/expand', {
            method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ job_id: jobId, resume_id: resumeId }),
          });
          box.innerHTML = renderGapExpand(d);
          box.dataset.loaded = '1';
          bindGapSave(box, resumeId);
        } catch (e) {
          box.innerHTML = `<div class="empty" style="color:var(--danger)">${esc(e.message || '展开失败')}</div>`;
        }
      });
    });
  });

  // 已投 / 撤销：只有一个动作。
  // 首次走 POST，已存在走 PATCH（接口幂等，重复点不会造出多条记录）
  body.querySelectorAll('[data-wb-applied]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      const next = btn.dataset.wbApplied === '1';
      await withLoading(btn, '…', async () => {
        try {
          if (appRes.exists) {
            await api(`/api/applications/${appRes.id}`, {
              method: 'PATCH',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ status: next ? 'applied' : 'candidate' }),
            });
          } else {
            await api('/api/applications', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ job_id: jobId, status: next ? 'applied' : 'candidate' }),
            });
          }
          toast(next ? '已标记为已投' : '已撤销');
          loadWorkbench(jobId);
          loadWorkbenchStats();
        } catch (e) { toast(e.message, true); }
      });
    });
  });

  const tailorBtn = body.querySelector('#btn-wb-tailor');
  tailorBtn.addEventListener('click', async () => {
    const resumeSel = document.getElementById('wb-resume');
    const rid = Number(resumeSel.value) || 0;
    if (!rid) { toast('先在上面选一份简历', true); return; }
    const resultBox = body.querySelector('#wb-tailor-result');
    await withLoading(tailorBtn, '生成中…', async () => {
      resultBox.innerHTML = '<div class="msg">正在按岗位改写并生成 Word，约 20–150 秒（模型网关较慢时）…</div>';
      try {
        const data = await api(`/api/resumes/${rid}/tailor/${jobId}`, { method: 'POST' });
        const originNote = data.origin === 'docx'
          ? '在你的原 Word 上只改文字，版式未动'
          : data.origin === 'pdf_converted'
            ? '原 PDF 已按原版式转成 Word，只改文字'
            : '原 PDF 无法保版式转换，此为重建版';
        resultBox.innerHTML = `
          <div class="item-meta">${esc(originNote)} · ${data.accepted} 处改动 · ¥${(data.cost_cny || 0).toFixed(4)}</div>
          ${data.download_url
            ? `<a class="link-btn" href="${data.download_url}" target="_blank" rel="noreferrer">下载 Word ↓</a>`
            : `<div class="item-meta" style="color:var(--danger)">${esc(data.note || '未生成')}</div>`}
          ${data.accepted === 0 && data.download_url ? '<div class="item-meta">内容与原文一致（没有需要自动改的地方）</div>' : ''}`;
      } catch (e) {
        resultBox.innerHTML = `<div class="item-meta" style="color:var(--danger)">${esc(e.message)}</div>`;
      }
    });
  });
}

async function loadWorkbenchStats() {
  const box = document.getElementById('wb-stats-box');
  if (!box) return;
  try {
    const s = await api('/api/applications/stats');
    // 没有任何投递记录时不占屏
    if (!s.tracked) { box.innerHTML = ''; return; }

    // 只给绝对数，不给"回复率"百分比。
    // 原因很实际：一轮求职通常只投十几家，样本不够时百分比会剧烈波动，
    // 而"投了 3 家、1 家有回应"是事实，"33% 回复率"是把噪音包装成结论。
    const notApplied = Math.max(s.tracked - s.applied, 0);
    box.innerHTML = `
      <div class="panel">
        <div class="panel-head"><h2>投递进展</h2></div>
        <div class="summary-bar">
          <div class="summary-item"><div class="n">${s.applied}</div><div class="t">已投</div></div>
          <div class="summary-item ${s.replied ? 'pass' : 'plain'}"><div class="n">${s.replied}</div><div class="t">有回应</div></div>
          <div class="summary-item"><div class="n">${notApplied}</div><div class="t">未投</div></div>
        </div>
        ${s.by_source.length ? `
          <table class="data-table">
            <thead>
              <tr><th>平台</th><th class="num-col">已投</th><th class="num-col">有回应</th></tr>
            </thead>
            <tbody>
              ${s.by_source.map((r) => `
                <tr>
                  <td>${esc(r.label)}</td>
                  <td class="num-col">${r.total}</td>
                  <td class="num-col">${r.replied}</td>
                </tr>`).join('')}
            </tbody>
          </table>
          <p class="hint">「有回应」指该岗位的聊天记录里出现过 HR 的消息，由浏览器扩展同步。</p>`
        : '<p class="hint">同步聊天记录后（在招聘网站沟通页打开「帮我回复」），这里会显示各平台有回应的岗位数。</p>'}
      </div>`;
  } catch {
    box.innerHTML = '';
  }
}

// 可选区块的绑定一律先判空：index.html 与新 app.js 版本不一致时
// （浏览器缓存了旧 HTML），直接 .addEventListener 会抛 TypeError，
// 整段脚本中断，页面变成"样式对但数据全空"——踩过一次，很难看出原因
const wbLoadBtn = document.getElementById('btn-wb-load');
if (wbLoadBtn) {
  wbLoadBtn.addEventListener('click', () => {
    const jobId = Number(document.getElementById('wb-job').value) || 0;
    if (!jobId) { toast('先选择岗位', true); return; }
    loadWorkbench(jobId);
  });
}
const wbResumeSel = document.getElementById('wb-resume');
if (wbResumeSel) {
  wbResumeSel.addEventListener('change', () => {
    const jobId = Number(document.getElementById('wb-job').value) || 0;
    if (jobId) loadWorkbench(jobId);
  });
}

/* ---------- 启动 ---------- */

/* ---------- 对话（ChatAgent，DeepSeek 式排布） ---------- */

const chatState = {
  conversationId: Number(localStorage.getItem('chatConversationId')) || null,
  sending: false,
  lastUserText: '',
};

function chatBox() {
  return document.getElementById('chat-msgs');
}

function scrollToBottom() {
  const el = document.getElementById('chat-scroll');
  if (el) el.scrollTop = el.scrollHeight;
}

function hideEmpty() {
  const el = document.getElementById('chat-empty');
  if (el) el.style.display = 'none';
}

function showEmpty() {
  const el = document.getElementById('chat-empty');
  if (el) el.style.display = '';
}

/** 清掉 Boss 链接里的跟踪参数，展示干净的投递地址 */
function cleanJobUrl(u) {
  try {
    const url = new URL(u);
    for (const key of [...url.searchParams.keys()]) {
      if (/^(pk|ka|lid|sessionid)$/i.test(key)) url.searchParams.delete(key);
    }
    return url.toString();
  } catch {
    return u;
  }
}

/** 转义后的文本里把 URL 变成可点的链接（回复模型偶尔仍会贴链接，兜底） */
function linkify(escaped) {
  return escaped.replace(/https?:\/\/[^\s<）)】，。]+/g, (raw) => {
    const href = cleanJobUrl(raw);
    return `<a href="${href}" target="_blank" rel="noreferrer">投递链接 ↗</a>`;
  });
}

function appendUser(text) {
  hideEmpty();
  const wrap = document.createElement('div');
  wrap.className = 'msg-user';
  const bubble = document.createElement('div');
  bubble.className = 'bubble';
  bubble.innerHTML = esc(text);
  wrap.appendChild(bubble);
  chatBox().appendChild(wrap);
  scrollToBottom();
}

function appendAssistant() {
  const wrap = document.createElement('div');
  wrap.className = 'msg-assistant';
  wrap.innerHTML = `
    <div class="msg-head"><img class="msg-mark" src="./logo96.png" alt=""><span class="msg-role">小新求职</span></div>
    <div class="msg-body"></div>`;
  chatBox().appendChild(wrap);
  scrollToBottom();
  return { root: wrap, body: wrap.querySelector('.msg-body') };
}

/**
 * 执行过程时间线。
 *
 * 用户原话：「我调用一个长任务我就会想知道 agent 现在到哪里了、用时多少」。
 * 所以这里必须显示三样东西，缺一不可：
 *   ① 到哪了   —— 当前步骤文字 + 第几步/已用时间
 *   ② 用了多久 —— 实时累加的计时器 + 每步的毫秒数
 *   ③ 哪步最慢 —— 每步一条按耗时缩放的细条，慢的自动更长
 *
 * timings 为空时（旧的非流式响应）退回只显示步骤文字，不报错。
 *
 * @param steps    步骤文字数组
 * @param running  是否进行中
 * @param timings  [{label, elapsed_ms, step_ms}]，与 steps 同序
 */
function traceHtml(steps, running, timings, retries) {
  if (!steps.length && !running) return '';
  timings = timings || [];

  // 后端在回复生成完会打一条「完成」收尾 —— 它只用来算总时长，
  // 不该在列表里显示成一个只有 0ms 的空步骤。
  // 后端在回复生成完会打一条「完成」收尾 —— 它不该显示成一个空步骤，
  // 但它的耗时必须并回上一步：否则「整理结果、生成回复…」显示 0ms，
  // 而实际那 2.7 秒是回复生成花掉的（实测踩到）。
  const isCoda = (t) => t === '完成';
  const merged = [];
  steps.forEach((label, i) => {
    const t = timings[i] || {};
    if (isCoda(label)) {
      const prev = merged[merged.length - 1];
      if (prev) prev.t = { ...prev.t, step_ms: (prev.t.step_ms || 0) + (t.step_ms || 0) };
      return;
    }
    merged.push({ label, t: { ...t } });
  });
  const steps2 = merged.map((x) => x.label);
  const timings2 = merged.map((x) => x.t);

  const last = steps2.length ? steps2[steps2.length - 1] : '准备中…';
  const totalMs = timings.length
    ? timings[timings.length - 1].elapsed_ms
    : 0;
  const totalTxt = totalMs ? fmtDuration(totalMs) : '';

  const summary = running
    ? `<span class="trace-spin"></span><span class="trace-now">${esc(last)}</span>`
      + (totalTxt ? `<span class="trace-elapsed" data-t0="${Date.now() - totalMs}">${totalTxt}</span>` : '')
    : `<span>已完成 ${steps2.length} 步</span>`
      + (totalTxt ? `<span class="trace-elapsed">${totalTxt}</span>` : '');

  // 每步耗时条：最长的那步占满，其余按比例。让人一眼看出慢在哪
  const maxStep = timings2.reduce((m, t) => Math.max(m, t.step_ms || 0), 0) || 1;
  const rows = steps2.map((label, i) => {
    const t = timings2[i] || {};
    const ms = t.step_ms;
    const barW = ms ? Math.max(3, Math.round((ms / maxStep) * 100)) : 0;
    const left = ms != null
      ? `<span class="trace-step-ms">${fmtDuration(ms)}</span>`
      : '';
    const bar = barW
      ? `<span class="trace-bar" style="width:${barW}%"></span>`
      : '';
    const cls = running && i === steps2.length - 1 ? ' class="trace-current"' : '';
    return `<li${cls}><span class="trace-step-text">${esc(label)}</span>`
      + `<span class="trace-step-right">${bar}${left}</span></li>`;
  }).join('');

  // 重试提示：不占步骤序号，用警示色单列。放在列表最下方 ——
  // 它说明"为什么看起来卡住了"，而不是"流程走到了第几步"。
  const retryRows = (retries || []).map((r) =>
    `<li class="trace-retry"><span class="trace-step-text">${esc(r)}</span></li>`
  ).join('');

  return `<details class="chat-trace"${running ? ' open' : ''}>
    <summary>${summary}</summary>
    <ol class="trace-list">${rows}${retryRows}</ol>
  </details>`;
}

/** 毫秒 → 人话时长：820ms / 8.2s / 1m 12s */
function fmtDuration(ms) {
  if (ms == null) return '';
  if (ms < 1000) return `${Math.round(ms)}ms`;
  const s = ms / 1000;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  return `${m}m ${Math.round(s - m * 60)}s`;
}

/** 进行中时让计时器自己跑，不依赖服务端再推事件 */
let traceTicker = null;
function startTraceTicker(root) {
  stopTraceTicker();
  const el = root && root.querySelector('.trace-elapsed[data-t0]');
  if (!el) return;
  const t0 = Number(el.dataset.t0) || Date.now();
  traceTicker = setInterval(() => {
    if (!document.body.contains(el)) { stopTraceTicker(); return; }
    el.textContent = fmtDuration(Date.now() - t0);
  }, 200);
}
function stopTraceTicker() {
  if (traceTicker) { clearInterval(traceTicker); traceTicker = null; }
}

/** 岗位以紧凑卡片嵌在回复里，可点链接投递 */
function renderChatJobs(jobs, directionHits) {
  if (!jobs || !jobs.length) return '';
  const label = { pass: '通过', confirm: '待确认', reject: '否决' };
  const cls = { pass: 'ok', confirm: 'warn', reject: 'bad' };
  // 方向全不匹配（directionHits==0）时：blocked（方向对但投不进）排在最前 ——
  // 它们是回复的主角。方向内有能投的（>0）时保持后端顺序，不再置顶：
  // 否则回复文字说"最值得看 Java"，视觉上却是"投不进"的卡片打头，自相矛盾
  // （2026-11-08 真实使用模拟发现）。discovered 卡片永远在前（对话的主角）。
  const rank = (j) =>
    j.column === 'discovered' ? 0
      : directionHits == null || directionHits === 0
        ? (j.column === 'blocked' ? 0 : j.off_direction ? 2 : 1)
        : (j.off_direction ? 2 : 1);
  jobs = [...jobs].sort((a, b) => rank(a) - rank(b));
  return `<div class="chat-jobs">${jobs.map((j) => {
    // 四种卡片：fit = 能投；blocked = 方向对但卡住；discovered = 官网主动搜索的新发现
    // （与检索结果区分开：没有分数判定，徽章标「官网新发现」，雷达判定去发现页看同口径卡片）
    const isBlocked = j.column === 'blocked';
    const isDiscovered = j.column === 'discovered';
    return `
    <div class="chat-job${isBlocked ? ' blocked' : ''}">
      <div class="chat-job-head">
        <span class="job-name-text">${esc(j.title || '未命名岗位')}</span>
        ${isBlocked
          ? `<span class="badge bad">方向对 · 投不进</span>`
          : isDiscovered
            ? `<span class="badge ok">官网新发现${j.urgent ? ' · 急招' : ''}</span>`
            : j.off_direction
              ? `<span class="badge warn">不是这个方向 · 能投</span>`
              : `<span class="badge ${cls[j.decision] || ''}">${label[j.decision] || j.decision || ''}</span>`}
        ${!isBlocked && !isDiscovered && j.score != null ? `<span class="score">${j.score} 分</span>` : ''}
        ${!isBlocked && j.url ? `<a class="apply-link" href="${cleanJobUrl(j.url)}" target="_blank" rel="noreferrer">去投递 ↗</a>` : ''}
      </div>
      <div class="item-meta">
        ${esc([j.company, j.city].filter(Boolean).join(' · '))}
      </div>
      ${isBlocked && (j.blockers || []).length
        ? `<div class="item-meta missed">卡在：${esc(j.blockers.join('；'))}</div>` : ''}
      ${!isBlocked && (j.missed_skills || []).length
        ? `<div class="item-meta missed">缺：${esc(j.missed_skills.join('、'))}</div>` : ''}
    </div>`;
  }).join('')}</div>`;
}

function addMsgActions(ctx, reply) {
  const bar = document.createElement('div');
  bar.className = 'msg-actions';
  const copy = document.createElement('button');
  copy.textContent = '复制';
  copy.addEventListener('click', async () => {
    try {
      await navigator.clipboard.writeText(reply || '');
      copy.textContent = '已复制';
      setTimeout(() => { copy.textContent = '复制'; }, 1500);
    } catch {
      copy.textContent = '复制失败';
    }
  });
  const retry = document.createElement('button');
  retry.textContent = '重新生成';
  retry.addEventListener('click', () => {
    if (!chatState.lastUserText || chatState.sending) return;
    sendChat(chatState.lastUserText);
  });
  bar.appendChild(copy);
  bar.appendChild(retry);
  ctx.body.appendChild(bar);
}


/** 渲染一条历史消息（刷新页面后恢复对话，不然等于没保存） */
function renderStoredMessage(msg) {
  if (msg.role === 'user') {
    appendUser(msg.content || '');
    return;
  }
  const ctx = appendAssistant();
  const meta = msg.meta || {};
  ctx.body.innerHTML =
    `<div class="msg-text">${linkify(esc(msg.content || '')).replace(/\n/g, '<br>')}</div>` +
    renderChatJobs(meta.jobs);
  addMsgActions(ctx, msg.content || '');
}

async function loadConversation(id) {
  try {
    const conv = await api(`/api/chat/${id}`);
    chatBox().innerHTML = '';
    hideEmpty();
    for (const msg of conv.messages || []) renderStoredMessage(msg);
    chatState.conversationId = conv.id;
    document.getElementById('chat-conv-id').textContent =
      `会话 #${conv.id}` + (conv.messages ? ` · ${conv.messages.length} 条` : '');
    if (!(conv.messages || []).length) showEmpty();
  } catch (e) {
    // 会话不存在（数据库被清过）时退回空状态，不要把用户卡在报错里
    chatState.conversationId = null;
    localStorage.removeItem('chatConversationId');
    document.getElementById('chat-conv-id').textContent = '新对话';
    showEmpty();
  }
}

async function toggleHistoryMenu() {
  const menu = document.getElementById('chat-history-menu');
  if (menu.classList.contains('open')) {
    menu.classList.remove('open');
    return;
  }
  menu.innerHTML = '<div class="hist-empty">读取中…</div>';
  menu.classList.add('open');
  try {
    const data = await api('/api/chat');
    const items = (data.items || []).slice(0, 15);
    if (!items.length) {
      menu.innerHTML = '<div class="hist-empty">还没有历史会话</div>';
      return;
    }
    menu.innerHTML = items.map((c) => `
      <button class="hist-item" data-conv="${c.id}">
        <span class="hist-title">${esc(c.title || '未命名会话')}</span>
        <span class="hist-meta">#${c.id} · ${c.messages} 条</span>
      </button>`).join('');
    menu.querySelectorAll('[data-conv]').forEach((btn) => {
      btn.addEventListener('click', () => {
        menu.classList.remove('open');
        loadConversation(Number(btn.dataset.conv));
      });
    });
  } catch (e) {
    menu.innerHTML = `<div class="hist-empty">${esc(e.message)}</div>`;
  }
}

async function sendChat(text) {
  if (chatState.sending) return;
  chatState.sending = true;
  chatState.lastUserText = text;
  document.getElementById('btn-chat-send').disabled = true;

  appendUser(text);
  const ctx = appendAssistant();

  const steps = [];
  const timings = [];
  const retries = [];
  const paint = (running) => {
    ctx.body.innerHTML = traceHtml(steps, running, timings, retries);
    if (running) startTraceTicker(ctx.body);
    else stopTraceTicker();
    scrollToBottom();
  };
  paint(true);

  try {
    const resp = await fetch('/api/chat/stream', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: text, conversation_id: chatState.conversationId }),
    });
    if (!resp.ok || !resp.body) throw new Error(`服务异常（${resp.status}）`);

    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let finished = false;
    while (!finished) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 2);
        if (!frame.startsWith('data:')) continue;
        const evt = JSON.parse(frame.slice(5).trim());
        if (evt.type === 'step') {
          // 重试提示单独收集，不混进正常步骤序号 ——
          // 它是"卡住了正在重试"的信号，不是流程的一步。
          // steps 保持字符串数组：下游（最终 steps、历史重放）都假定它是字符串。
          if (/失败（.*秒后重试/.test(evt.label)) {
            retries.push(evt.label);
          } else {
            steps.push(evt.label);
          }
          timings.push({
            label: evt.label,
            elapsed_ms: evt.elapsed_ms,
            step_ms: evt.step_ms,
          });
          paint(true);
        } else if (evt.type === 'done') {
          finished = true;
          chatState.conversationId = evt.conversation_id;
          localStorage.setItem('chatConversationId', String(evt.conversation_id));
          document.getElementById('chat-conv-id').textContent = `会话 #${evt.conversation_id}`;
          const finalSteps = evt.steps || steps;
          stopTraceTicker();
          ctx.body.innerHTML =
            `${traceHtml(finalSteps, false, evt.timings || timings)}<div class="msg-text">${linkify(esc(evt.reply || '')).replace(/\n/g, '<br>')}</div>` +
            renderChatJobs(evt.jobs, evt.direction_hits);
          addMsgActions(ctx, evt.reply || '');
          scrollToBottom();
        } else if (evt.type === 'error') {
          throw new Error(evt.message || '处理失败');
        }
      }
    }
  } catch (e) {
    // 流式不可用时退回一次性接口，保证功能不被传输层绑死
    try {
      const data = await api('/api/chat', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: text, conversation_id: chatState.conversationId }),
      });
      chatState.conversationId = data.conversation_id;
      localStorage.setItem('chatConversationId', String(data.conversation_id));
      document.getElementById('chat-conv-id').textContent = `会话 #${data.conversation_id}`;
      const finalSteps = data.steps || steps;
      stopTraceTicker();
      ctx.body.innerHTML =
        `${traceHtml(finalSteps, false, data.timings || timings)}<div class="msg-text">${linkify(esc(data.reply || '')).replace(/\n/g, '<br>')}</div>` +
        renderChatJobs(data.jobs, data.direction_hits);
      addMsgActions(ctx, data.reply || '');
    } catch (e2) {
      ctx.body.innerHTML = `<div class="msg-text" style="color:var(--danger)">${esc(e2.message || e.message)}</div>`;
    }
  } finally {
    chatState.sending = false;
    document.getElementById('btn-chat-send').disabled = false;
    scrollToBottom();
  }
}

function autosizeInput(el) {
  el.style.height = 'auto';
  el.style.height = `${Math.min(el.scrollHeight, 150)}px`;
}

document.getElementById('btn-chat-send').addEventListener('click', () => {
  const input = document.getElementById('chat-input');
  const text = input.value.trim();
  if (!text) return;
  input.value = '';
  autosizeInput(input);
  sendChat(text);
});

document.getElementById('chat-input').addEventListener('keydown', (ev) => {
  if (ev.key === 'Enter' && !ev.shiftKey) {
    ev.preventDefault();
    document.getElementById('btn-chat-send').click();
  }
});
document.getElementById('chat-input').addEventListener('input', (ev) => {
  autosizeInput(ev.currentTarget);
});

document.getElementById('btn-chat-new').addEventListener('click', () => {
  chatState.conversationId = null;
  chatState.lastUserText = '';
  localStorage.removeItem('chatConversationId');
  document.getElementById('chat-conv-id').textContent = '新对话';
  chatBox().innerHTML = '';
  document.getElementById('chat-history-menu').classList.remove('open');
  showEmpty();
  document.getElementById('chat-input').focus();
});

document.getElementById('btn-chat-history').addEventListener('click', (ev) => {
  ev.stopPropagation();
  toggleHistoryMenu();
});
document.addEventListener('click', (ev) => {
  const menu = document.getElementById('chat-history-menu');
  if (menu && !menu.contains(ev.target)) menu.classList.remove('open');
});

// 页面加载时恢复上一次的会话：会话是存库的，不该刷新就消失
if (chatState.conversationId) {
  loadConversation(chatState.conversationId);
}

document.getElementById('chat-samples').addEventListener('click', (ev) => {
  const btn = ev.target.closest('[data-sample]');
  if (btn) sendChat(btn.dataset.sample);
});

/* ---------- 求职偏好（L1 记忆，对话里说的） ---------- */

// 命名区分（很重要，用户被绕晕过）：
//   求职偏好（本模块）   = 用户在对话里说的主观意愿 → 用来筛岗位
//   简历画像（简历页）   = LLM 从简历文件抽出的客观事实 → 用来算匹配分和定制简历
// 两者存在不同的表（user_profile / resume_profile），用途也不同

// 槽位中文名。后端 writer.LABELS 有一份同样的，但前端要做「全部槽位都列出来，
// 没值的显示为空」——只列已写入的，用户看不出还能被记住什么
/* 槽位定义。字段顺序：
     [key, 标签, 控件类型, 可选项?, 说明?]

   为什么按类型给不同控件（用户实测提出「这里不应该是有选项可以选择的吗
   你这里做的也太简单了吧」）
     原来所有槽位都是同一个裸文本框 —— 用户要手打「深圳、广州」，
     还得记住顿号分隔。而「岗位类型」只有实习/校招/社招三种可能，
     「接受外包」只有接受/不接受两种 —— 这些本来就该点选。
     裸文本框还有个隐患：手打「深圳」和「深圳市」会被当成两个城市。

   控件类型：
     multi  多选（点 chip 切换），值存成数组
     single 单选（点 chip 切换），值存字符串
     bool   二态开关，值存 true/false
     text   自由文本（薪资底线这种确实没有枚举） */
const PROFILE_SLOTS = [
  {
    key: 'cities', label: '目标城市', kind: 'multi',
    options: ['深圳', '广州', '佛山', '东莞', '珠海', '惠州', '中山',
              '北京', '上海', '杭州', '成都', '武汉', '南京', '苏州', '西安'],
    hint: '点选你愿意去的城市，可多选',
  },
  {
    key: 'job_nature', label: '岗位类型', kind: 'single',
    options: ['实习', '校招', '社招', '兼职', '远程'],
    hint: '点选你的求职类型',
  },
  {
    key: 'target_roles', label: '公司偏好', kind: 'multi',
    options: ['大厂', '国企', '央企', '外企', '上市公司', '创业公司',
              '研究院', '甲方', '乙方'],
    hint: '你倾向的公司类型，可多选',
  },
  {
    key: 'salary_floor', label: '薪资底线', kind: 'text',
    placeholder: '如 8k、15万/年',
    hint: '低于这个数的不看（可留空）',
  },
  {
    key: 'edu_level', label: '学历', kind: 'single',
    options: ['大专', '本科', '硕士', '博士'],
    hint: '你目前的最高学历',
  },
  {
    key: 'work_auth', label: '届别/身份', kind: 'single',
    options: ['2026 届', '2027 届', '2028 届', '2029 届', '应届', '往届'],
    hint: '决定校招/实习能不能投',
  },
  {
    key: 'hard_constraints', label: '硬性要求', kind: 'multi',
    options: ['双休', '不加班', '五险一金', '远程', '弹性工作',
              '班车', '包住', '965', '955'],
    hint: '必须满足的条件，可多选',
  },
  {
    key: 'excluded_companies', label: '排除的公司', kind: 'multi',
    options: ['字节', '腾讯', '阿里', '美团', '华为', '京东',
              '百度', '网易', '小米', '滴滴', '拼多多'],
    hint: '不想去的公司，可多选',
  },
  {
    key: 'accept_outsourcing', label: '接受外包', kind: 'bool',
    hint: '外包/人力派遣岗位要不要',
  },
  {
    key: 'accept_relocation', label: '接受异地', kind: 'bool',
    hint: '是否接受需要搬家的城市',
  },
];

/** 按 key 取槽位定义 */
function slotDef(key) {
  return PROFILE_SLOTS.find((s) => s.key === key) || { key, label: key, kind: 'text' };
}

function fmtSlotValue(value, kind) {
  if (value === null || value === undefined || value === '') return '';
  if (kind === 'bool' || typeof value === 'boolean') {
    if (typeof value === 'boolean') return value ? '接受' : '不接受';
    if (typeof value === 'string') return value;
  }
  return Array.isArray(value) ? value.join('、') : String(value);
}

function profileSlotsBox() {
  return document.getElementById('profile-slots');
}

async function loadProfileDrawer() {
  const box = profileSlotsBox();
  box.innerHTML = '<div class="empty">加载中…</div>';
  let data;
  try {
    data = await api('/api/profile');
  } catch (err) {
    box.innerHTML = `<div class="empty">读取失败：${esc(err.message)}</div>`;
    return;
  }
  renderProfileSlots(data.profile || {});
  renderProfileHistory(data.history || []);
}

function renderProfileSlots(profile) {
  const box = profileSlotsBox();
  const rows = PROFILE_SLOTS.map((def) => {
    const { key, label, kind, options, hint, placeholder } = def;
    const slot = profile[key];
    const value = slot ? fmtSlotValue(slot.value, kind) : '';
    const evidence = slot && slot.evidence ? slot.evidence : '';
    // 证据放在值旁边：用户看到"目标城市：深圳、广州"，能立刻回想
    // 是自己在哪句话里说的 —— 抽错的时候这就是唯一的定位线索
    const evHtml = evidence
      ? `<span class="profile-slot-ev" title="原话：${esc(evidence)}">「${esc(evidence)}」</span>`
      : '';
    const acts = slot
      ? `<button class="link-btn" data-profile-edit="${key}">改</button>
         <button class="link-btn" data-profile-del="${key}">删</button>`
      : `<button class="link-btn" data-profile-edit="${key}">添加</button>`;

    return `<div class="profile-slot" data-slot="${key}">
      <span class="profile-slot-key">${esc(label)}</span>
      <span class="profile-slot-val${value ? '' : ' is-blank'}">${value ? esc(value) : '未设置'}</span>
      ${evHtml}
      <span class="profile-slot-acts">${acts}</span>
      <div class="profile-slot-editor" hidden>
        ${renderSlotEditor(def, slot ? slot.value : null)}
        <div class="slot-editor-foot">
          <p class="profile-slot-hint">${esc(hint || '')}</p>
          <button class="primary small" data-profile-save="${key}">保存</button>
          <button class="link-btn" data-profile-cancel="${key}">取消</button>
        </div>
      </div>
    </div>`;
  });
  const count = Object.keys(profile).length;
  box.innerHTML =
    `<p class="hint" style="margin:0 0 8px">已记住 ${count} 项。为空表示系统还没从对话里得出这一项。</p>` +
    rows.join('');
}

/** 按控件类型渲染编辑区。
 *
 *  为什么不用一个通用 input：
 *    · 城市/公司类型/硬性要求是**有限枚举** —— 手打会造出"深圳"和"深圳市"两个值
 *    · 岗位类型/学历/届别是**单选** —— 手打容易造出"本科在读"这种下游认不出的值
 *    · 接受外包/异地是**二态** —— 三段式下拉（未设置/接受/不接受）比输入"是"更清楚
 *  只有薪资底线确实没有枚举，才用文本框。
 */
function renderSlotEditor(def, currentValue) {
  const { key, kind, options, placeholder } = def;

  if (kind === 'bool') {
    const cur = currentValue === true ? 'true' : currentValue === false ? 'false' : '';
    return `<div class="slot-choice" data-choice-key="${key}" data-kind="bool">
      ${[['', '未设置'], ['true', '接受'], ['false', '不接受']].map(([v, t]) =>
        `<button type="button" class="slot-opt${cur === v ? ' on' : ''}"
           data-opt-value="${v}">${t}</button>`).join('')}
    </div>`;
  }

  if (kind === 'single' || kind === 'multi') {
    const chosen = kind === 'multi'
      ? (Array.isArray(currentValue) ? currentValue : (currentValue ? [currentValue] : []))
      : [currentValue == null ? '' : String(currentValue)];
    const chosenSet = new Set(chosen.filter((c) => c !== '' && c != null));
    // 已有值不在预置选项里时补一个 chip，否则用户改的时候会"看不见自己原来的值"
    const extra = kind === 'multi'
      ? [...chosenSet].filter((c) => !options.includes(c))
      : (chosen[0] && !options.includes(chosen[0]) ? [chosen[0]] : []);
    const allOpts = [...options, ...extra];
    return `<div class="slot-choice" data-choice-key="${key}" data-kind="${kind}">
      ${allOpts.map((opt) =>
        `<button type="button" class="slot-opt${chosenSet.has(opt) ? ' on' : ''}"
           data-opt-value="${esc(opt)}">${esc(opt)}</button>`).join('')}
    </div>`;
  }

  // text：确实没有枚举的槽位
  return `<input type="text" data-editor="${key}" placeholder="${esc(placeholder || '')}"
    value="${esc(currentValue == null ? '' : String(currentValue))}">`;
}

/** 展开某一行的编辑区。text 类型预填当前值，点选类型直接显示当前选中项 */
function openProfileEditor(key) {
  const row = profileSlotsBox().querySelector(`[data-slot="${key}"]`);
  if (!row) return;
  const editor = row.querySelector('.profile-slot-editor');
  editor.hidden = false;
  const input = row.querySelector(`[data-editor="${key}"]`);
  if (input) {
    input.focus();
    input.select();
  }
}

/** 把点选结果转成后端要的值 */
function readSlotEditorValue(key) {
  const def = slotDef(key);
  const row = profileSlotsBox().querySelector(`[data-slot="${key}"]`);
  if (!row) return null;

  if (def.kind === 'bool') {
    const on = row.querySelector('.slot-opt.on');
    const v = on ? on.dataset.optValue : '';
    if (v === 'true') return true;
    if (v === 'false') return false;
    return null;  // 未设置 → 后端按"删除该槽位"处理
  }
  if (def.kind === 'multi') {
    return [...row.querySelectorAll('.slot-opt.on')].map((b) => b.dataset.optValue);
  }
  if (def.kind === 'single') {
    const on = row.querySelector('.slot-opt.on');
    return on ? on.dataset.optValue : '';
  }
  const input = row.querySelector(`[data-editor="${key}"]`);
  return input ? input.value.trim() : '';
}

function renderProfileHistory(history) {
  const box = document.getElementById('profile-history');
  if (!history.length) {
    box.innerHTML = '<div class="empty">还没有变更记录。</div>';
    return;
  }
  const labelOf = (k) => slotDef(k).label;
  box.innerHTML = history.map((h) => {
    const when = (h.changed_at || '').replace('T', ' ').slice(5, 16);
    const before = h.old_value === null || h.old_value === undefined
      ? '（空）' : fmtSlotValue(h.old_value, 'text');
    const after = h.new_value === null || h.new_value === undefined
      ? '（清空）' : fmtSlotValue(h.new_value, 'text');
    const ev = h.evidence ? `，依据：「${esc(h.evidence)}」` : '';
    return `<div class="profile-hist-row">
      <span class="profile-hist-time">${esc(when)}</span>
      <span class="profile-hist-body"><b>${esc(labelOf(h.key))}</b>
        ${esc(before)} → ${esc(after)}${ev}</span>
    </div>`;
  }).join('');
}

/** 保存某个槽位。value 由 readSlotEditorValue 按控件类型产出，这里只做校验与提交。 */
async function saveProfileSlot(key, value) {
  const def = slotDef(key);

  // null 表示"未设置"（bool 三态选了「未设置」）→ 直接删掉这个槽位
  if (value === null) {
    await doDeleteProfileSlot(key, { silent: true });
    return;
  }
  if (def.kind === 'multi') {
    if (!Array.isArray(value) || !value.length) {
      toast('至少选一项，不想要请点「删」', true);
      return;
    }
  } else if (def.kind === 'bool') {
    // readSlotEditorValue 已转成 true/false，这里不会走到
  } else if (typeof value === 'string' && !value.trim()) {
    toast('值不能为空，不想要请点「删」', true);
    return;
  }

  try {
    await api(`/api/profile/${encodeURIComponent(key)}`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value, evidence: '用户在偏好面板手动设置' }),
    });
    toast('已保存');
    loadProfileDrawer();
  } catch (err) {
    toast(`保存失败：${err.message}`, true);
  }
}

async function deleteProfileSlot(key) {
  // 不用 window.confirm：嵌入式 webview 里常被拦截（返回 false 或 null），
  // 用户点「删」会静默失效。改成按钮二次确认
  const row = profileSlotsBox().querySelector(`[data-slot="${key}"]`);
  if (!row) return;
  const acts = row.querySelector('.profile-slot-acts');
  const original = acts.innerHTML;
  acts.innerHTML = `<span style="font-size:11.5px;color:var(--danger)">确定删除？</span>
    <button class="link-btn" data-profile-del-confirm="${key}"
      style="color:var(--danger);font-weight:600">删</button>
    <button class="link-btn" data-profile-del-cancel="${key}">取消</button>`;
  acts.dataset.prev = original;
}

async function doDeleteProfileSlot(key) {
  try {
    await api(`/api/profile/${encodeURIComponent(key)}`, { method: 'DELETE' });
    toast('已删除');
    loadProfileDrawer();
  } catch (err) {
    toast(`删除失败：${err.message}`, true);
  }
}

document.getElementById('btn-profile-drawer').addEventListener('click', () => {
  const drawer = document.getElementById('profile-drawer');
  drawer.hidden = !drawer.hidden;
  if (!drawer.hidden) loadProfileDrawer();
});
document.getElementById('btn-profile-close').addEventListener('click', () => {
  document.getElementById('profile-drawer').hidden = true;
});

// 抽屉里的所有交互走一个委托：行是动态渲染的，
// 每行单独绑事件会在每次重新渲染后全部失效
profileSlotsBox().addEventListener('click', (ev) => {
  // 点选 chip：单选是把同组其他项取消，多选是切换
  const opt = ev.target.closest('.slot-opt');
  if (opt) {
    const group = opt.closest('.slot-choice');
    const kind = group.dataset.kind;
    if (kind === 'single' || kind === 'bool') {
      group.querySelectorAll('.slot-opt').forEach((b) => b.classList.remove('on'));
      // 再点一次同一个 = 取消选择（bool 的「未设置」本身就是空值按钮）
      if (!opt.classList.contains('on')) opt.classList.add('on');
      else if (kind === 'single') opt.classList.add('on');
    } else {
      opt.classList.toggle('on');
    }
    return;
  }

  const save = ev.target.closest('[data-profile-save]');
  if (save) {
    const key = save.dataset.profileSave;
    saveProfileSlot(key, readSlotEditorValue(key));
    return;
  }
  const cancel = ev.target.closest('[data-profile-cancel]');
  if (cancel) {
    const row = cancel.closest('.profile-slot');
    row.querySelector('.profile-slot-editor').hidden = true;
    return;
  }
  const edit = ev.target.closest('[data-profile-edit]');
  if (edit) { openProfileEditor(edit.dataset.profileEdit); return; }

  const del = ev.target.closest('[data-profile-del]');
  if (del) { deleteProfileSlot(del.dataset.profileDel); return; }

  const confirmDel = ev.target.closest('[data-profile-del-confirm]');
  if (confirmDel) { doDeleteProfileSlot(confirmDel.dataset.profileDelConfirm); return; }

  const cancelDel = ev.target.closest('[data-profile-del-cancel]');
  if (cancelDel) {
    const row = cancelDel.closest('.profile-slot');
    const acts = row.querySelector('.profile-slot-acts');
    // 重新渲染这一行比记住原 HTML 更可靠（外面还可能有别的状态）
    loadProfileDrawer();
    return;
  }
});

// 回车直接保存，Esc 收起 —— 输入框是这一页最高频的操作
profileSlotsBox().addEventListener('keydown', (ev) => {
  const input = ev.target.closest('[data-editor]');
  if (!input) return;
  const key = input.dataset.editor;
  if (ev.key === 'Enter') {
    ev.preventDefault();
    saveProfileSlot(key, readSlotEditorValue(key));
  } else if (ev.key === 'Escape') {
    input.closest('.profile-slot').querySelector('.profile-slot-editor').hidden = true;
  }
});

/* ---------- 发现（岗位雷达） ---------- */

// 公司分档。T0/T1 是"值得优先投入时间"的两档，T2 不是不能去，是需要单独核实，
// X 是外包/人力供应商 —— 去了简历增值低，所以单独用红色标出来
const TIER_META = {
  T0: { cls: 'tier-t0', label: 'T0 首选' },
  T1: { cls: 'tier-t1', label: 'T1 值得投' },
  T2: { cls: 'tier-t2', label: 'T2 保底' },
  X: { cls: 'tier-x', label: 'X 慎投' },
};

const GRADE_META = {
  reachable: { cls: 'ok', label: '达标' },
  stretch: { cls: 'warn', label: '够一够' },
  unknown: { cls: 'info', label: '待确认' },
  blocked: { cls: 'bad', label: '已排除' },
};

const radarState = { data: null, showBlocked: false };

async function loadRadar() {
  const box = document.getElementById('radar-list');
  if (!box) return;
  try {
    const q = radarState.showBlocked ? '?include_blocked=true&limit=200' : '?limit=80';
    const data = await api('/api/radar' + q);
    radarState.data = data;
    fillRadarPref(data.pref);
    renderRadarVerdict(data);
    renderRadarList(data);
  } catch (err) {
    box.innerHTML = `<div class="empty">雷达加载失败：${esc(err.message || err)}</div>`;
  }
}

function fillRadarPref(pref) {
  if (!pref) return;
  document.getElementById('radar-stage').value = pref.stage || 'internship';
  document.getElementById('radar-cities').value = (pref.cities || []).join(',');
  document.getElementById('radar-year').value = pref.graduation_year || '';
  document.getElementById('radar-edu').value = pref.edu_level || '本科';
  document.getElementById('radar-outsourcing').checked = !!pref.accept_outsourcing;

  // 城市来源提示（2026-12-14 修的真 bug）
  //   原来发现页读的是自己的 radar_pref.cities，和对话页的「求职偏好」
  //   是两份数据。用户偏好设了深圳+广州，发现页却提示「深圳超出通勤范围
  //   （佛山/广州）」—— 因为那份配置是早先存的，界面上根本没有入口能改。
  //   现在城市统一以求职偏好为准，这里标出来源，用户才知道去哪改。
  const hint = document.getElementById('radar-cities-hint');
  if (hint) {
    const fromProfile = pref.cities_source === 'profile';
    hint.textContent = fromProfile ? '来自求职偏好' : '来自发现页配置';
    hint.className = 'field-hint' + (fromProfile ? ' from-profile' : '');
  }
}

function renderRadarVerdict(data) {
  const box = document.getElementById('radar-verdict');
  if (!box) return;
  const v = data.verdict || { level: 'ok', text: '' };
  const counts = data.grade_counts || {};
  const chip = (n, label, cls) =>
    `<span class="stat-chip ${cls}"><b>${n}</b>${label}</span>`;
  const gaps = data.data_gaps || {};

  // 四个数字是同一次分档的结果，必须让用户能一眼对上账：
  //   可达 + 够一够 + 待确认 + 已排除 = 全库。
  // 之前 chip 写「个勉强」——「勉强」是我当初判"能不能投"时的口语，
  // 用户读成"不建议投"，和 stretch 的语义（够一够能到）相反。
  const sum = (counts.reachable || 0) + (counts.stretch || 0)
            + (counts.unknown || 0) + (counts.blocked || 0);
  const balanced = sum === (data.total_jobs || 0);

  box.innerHTML = `
    <div class="panel verdict-panel ${v.level}">
      <div class="verdict-text">${esc(v.text)}</div>
      <div class="verdict-stats">
        ${chip(counts.reachable || 0, '个达标', 'ok')}
        ${chip(counts.stretch || 0, '个够一够', 'warn')}
        ${chip(counts.unknown || 0, '个待确认', 'info')}
        ${chip(counts.blocked || 0, '个已排除', 'bad')}
      </div>
      <div class="verdict-gap">
        全库 ${data.total_jobs || 0} 个：
        ${counts.reachable || 0} 达标 + ${counts.stretch || 0} 够一够 + ${counts.unknown || 0} 待确认 + ${counts.blocked || 0} 已排除
        = ${sum}${balanced ? ' ✓' : '（对不上，这是 bug）'}。
        首页的「可达岗位」只算达标那一档。
      </div>
      ${gaps.no_company
        ? `<div class="verdict-gap">其中 ${gaps.no_company} 个岗位没抓到公司名，无法评价公司质量；点开原站详情页重新抓一次就能补上。</div>`
        : ''}
    </div>`;
  const blockedInPage = (data.items || []).filter((i) => i.gate && i.gate.grade === 'blocked').length;
  document.getElementById('radar-count').textContent = data.blocked_hidden === 0 && blockedInPage
    ? `${data.total_jobs} 个岗位 · 当前显示 ${data.returned} 个（含 ${blockedInPage} 个已排除）`
    : `${data.total_jobs} 个岗位里留下 ${data.returned} 个`;
}

function renderRadarList(data) {
  const box = document.getElementById('radar-list');
  const items = data.items || [];
  if (!items.length) {
    box.innerHTML = '<div class="empty">没有一个岗位通过筛选。先看上面的「该搜什么」，换关键词补一批数据。</div>';
    return;
  }

  box.innerHTML = items.map((it) => {
    const g = GRADE_META[it.gate.grade] || GRADE_META.unknown;
    const tier = TIER_META[it.company_score.tier] || TIER_META.T2;
    const cp = it.company_profile || {};
    const companyLine = [
      it.company || '公司未知',
      cp.parent ? `${cp.parent}旗下` : '',
      cp.industry || '',
      cp.nature || '',
    ].filter(Boolean).join(' · ');

    const exp = it.exp_min != null
      ? `${it.exp_min}${it.exp_max != null ? '–' + it.exp_max : '+'} 年`
      : '';
    const years = (it.graduate_years || []).length
      ? `${it.graduate_years.join('/')} 届` : '';

    const why = [
      ...(it.gate.positives || []).map((t) => `<span class="why ok">✓ ${esc(t)}</span>`),
      ...(it.gate.cautions || []).map((t) => `<span class="why warn">! ${esc(t)}</span>`),
      ...(it.gate.blockers || []).map((t) => `<span class="why bad">× ${esc(t)}</span>`),
    ];

    // 公司加减分理由只取前两条：全列出来会把卡片撑爆，而用户真正需要的
    // 是"为什么这家公司在这个档位"，两条足够看出主要依据
    const companyWhy = (it.company_score.reasons || []).slice(0, 2)
      .map((t) => `<span class="why plain">${esc(t)}</span>`).join('');

    const skills = (it.must_have_skills || []).slice(0, 5)
      .map((s) => `<span class="chip chip-clip" title="${esc(s)}">${esc(s)}</span>`).join('');

    const m = it.match || {};
    const matchLine = m.must
      ? `<span class="match-line">必备技能命中 ${m.hit}/${m.must}${m.reliable ? '' : '（岗位信息不全，仅供参考）'}</span>`
      : '';

    return `
      <div class="item radar-item ${it.gate.grade}">
        <div class="item-row">
          <div class="radar-num">
            <b>${Math.round(it.radar_score)}</b>
            <span>雷达分</span>
          </div>
          <div class="item-main">
            <div class="item-title">
              <span>${esc(it.title || '（未命名）')}</span>
              <span class="badge ${g.cls}">${g.label}</span>
              <span class="badge ${tier.cls}">${tier.label} ${Math.round(it.company_score.score)}</span>
              ${it.job_nature ? `<span class="badge">${esc(it.job_nature)}</span>` : ''}
              ${it.city ? `<span class="badge">${esc(it.city)}</span>` : ''}
              ${it.edu_level ? `<span class="badge">${esc(it.edu_level)}</span>` : ''}
              ${years ? `<span class="badge info">${esc(years)}</span>` : ''}
              ${it.salary_raw ? `<span class="badge">${esc(it.salary_raw)}</span>` : ''}
            </div>
            <div class="item-meta">
              ${esc(companyLine)}
              ${cp.note ? ` · <span class="co-note">${esc(cp.note)}</span>` : ''}
            </div>
            <div class="radar-why">
              ${why.join('')}
              ${matchLine ? `<span class="why plain">${matchLine}</span>` : ''}
              ${companyWhy}
            </div>
            ${skills ? `<div class="chips" style="margin-top:8px">${skills}</div>` : ''}
            <div class="item-meta" style="margin-top:6px">
              #${it.job_id}${it.url ? ` · <a class="jd-link" href="${esc(it.url)}" target="_blank" rel="noreferrer">原站链接 ↗</a>` : ''}
              ${it.exp_min != null ? ` · 经验 ${esc(exp)}` : ''}
            </div>
          </div>
          <div class="item-actions">
            <button class="small" data-workbench="${it.job_id}">工作台</button>
          </div>
        </div>
      </div>`;
  }).join('');
}

async function loadRadarPlan() {
  const box = document.getElementById('radar-plan-body');
  if (!box) return;
  try {
    const p = await api('/api/radar/plan');
    renderRadarPlan(box, p);
  } catch (err) {
    box.innerHTML = `<div class="empty">搜索计划加载失败：${esc(err.message || err)}</div>`;
  }
}

function renderRadarPlan(box, p) {
  document.getElementById('radar-plan-stage').textContent = {
    internship: '实习优先',
    campus: '校招优先',
    both: '实习 + 校招',
  }[p.stage] || p.stage;

  const kws = (p.keywords || []).map((k) => `
    <button class="plan-chip" data-copy="${esc(k.q)}" title="${esc(k.why)}">
      ${esc(k.q)}
    </button>`).join('');

  const cos = (p.company_targets || []).map((c) => {
    const tier = TIER_META[c.tier] || TIER_META.T2;
    return `
      <div class="plan-co">
        <button class="co-name" data-copy="${esc(c.company)}">${esc(c.company)}</button>
        <span class="badge ${tier.cls}">${tier.label}</span>
        <span class="plan-co-meta">${esc(c.city || '')}${c.in_library ? ` · 库里 ${c.in_library} 条` : ' · 库里没有'}</span>
        <div class="plan-co-why">${esc(c.why)}</div>
      </div>`;
  }).join('');

  const f = p.filters || {};
  box.innerHTML = `
    <p class="hint" style="margin-top:0">点关键词或公司名复制，粘到招聘网站的搜索框。给的是词，不是链接 —— 平台的搜索参数一改版，拼好的链接会静默抓空。</p>
    <p class="hint">搜出结果后，把那个结果页的网址粘到扩展弹窗的「批量采集」里，它会翻几页把卡片抓进来（只抓摘要）。抓完回到这里点「重新扫描」，候选池会重排。</p>
    <div class="plan-section">
      <div class="plan-label">关键词</div>
      <div class="plan-chips">${kws || '<span class="hint">没有可用关键词</span>'}</div>
    </div>
    <div class="plan-section">
      <div class="plan-label">筛选条件</div>
      <div class="chips">
        <span class="chip">学历 ${esc(f.degree || '')}</span>
        <span class="chip">经验 ${esc(f.experience || '')}</span>
        ${f.graduate_year ? `<span class="chip">${f.graduate_year} 届</span>` : ''}
        ${(f.avoid || []).map((a) => `<span class="chip chip-avoid">避开：${esc(a)}</span>`).join('')}
      </div>
    </div>
    <div class="plan-section">
      <div class="plan-label">按公司直搜（命中率最高）</div>
      <div class="plan-companies">${cos || '<span class="hint">还没有可推荐的公司</span>'}</div>
    </div>
    <div class="plan-section">
      <div class="plan-label">操作要点</div>
      <ul class="plan-tips">${(p.tips || []).map((t) => `<li>${esc(t)}</li>`).join('')}</ul>
    </div>`;
}

async function saveRadarPref() {
  const btn = document.getElementById('btn-radar-save');
  const cities = document.getElementById('radar-cities').value
    .split(/[,，\s]+/).map((s) => s.trim()).filter(Boolean);
  const year = Number(document.getElementById('radar-year').value) || null;
  const payload = {
    stage: document.getElementById('radar-stage').value,
    cities,
    graduation_year: year,
    edu_level: document.getElementById('radar-edu').value,
    accept_outsourcing: document.getElementById('radar-outsourcing').checked,
  };
  await withLoading(btn, '保存中…', async () => {
    await api('/api/radar/pref', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
    setStatus('radar-status', '口径已更新', 'done');
    await loadRadar();
    await loadRadarPlan();
  });
}

document.addEventListener('click', (ev) => {
  const copyBtn = ev.target.closest('[data-copy]');
  if (!copyBtn) return;
  const text = copyBtn.dataset.copy;
  navigator.clipboard?.writeText(text).then(
    () => toast(`已复制「${text}」，粘到招聘网站搜索框`),
    () => toast('复制失败，手动选中复制即可', true),
  );
});

const radarShowBlocked = document.getElementById('radar-show-blocked');
if (radarShowBlocked) {
  radarShowBlocked.addEventListener('change', (ev) => {
    radarState.showBlocked = ev.currentTarget.checked;
    loadRadar();
  });
}
document.getElementById('btn-radar-save')?.addEventListener('click', saveRadarPref);
document.getElementById('btn-radar-refresh')?.addEventListener('click', () => {
  setStatus('radar-status', '');
  loadRadar();
});

/* ---------- 主动搜索（DiscoverAgent，官网直达） ----------
   与扩展「一键发现」的分工：那边去招聘平台搜索（需要浏览器登录态），
   这里去公司官网招聘页直抓（后端 httpx，限速 + 预算硬出口）。
   进度用 chat 的 SSE reader 模式；判定复用雷达卡片，不在这里重算。 */
const discoverState = { running: false, lastSummary: null };

/**
 * 搜索发现面板：显示搜索能力是否可用，未配置时给可复制的配置指引。
 *
 * 为什么要把"未配置"也显示出来
 *   发现页原来只有「抓已有来源」，用户不知道还有"搜索发现"这个能力，
 *   也不知道要配什么。把状态和申请地址直接摆在页面上，
 *   比写在 README 里有效得多。
 */
async function loadSearchCapabilities() {
  const box = document.getElementById('search-body');
  const status = document.getElementById('search-status');
  if (!box) return;
  let cap;
  try {
    cap = await api('/api/discover/capabilities');
  } catch (e) {
    box.innerHTML = `<div class="empty">${esc(e.message || '加载失败')}</div>`;
    return;
  }

  const s = cap.search || {};
  if (status) {
    status.textContent = s.available ? `已启用 · ${s.provider}` : '未配置';
    status.style.color = s.available ? 'var(--ok)' : '';
  }

  if (s.available) {
    box.innerHTML = `
      <p class="hint" style="margin-top:0">
        已启用 <b>${esc(s.provider)}</b>。跑一轮主动发现时，会先搜城市里的公司，
        再去找它们的招聘页抓具体岗位。
      </p>`;
    return;
  }

  // 未配置：给三个可选 provider 的申请地址 + 可复制的 env 片段
  const cards = (s.providers || []).map((p) => `
    <div class="auto-item">
      <div class="auto-title">${esc(p.name)}</div>
      <p class="auto-desc">${esc(p.desc)}</p>
      <a class="jd-link" href="${esc(p.signup)}" target="_blank" rel="noreferrer">申请 key ↗</a>
    </div>`).join('');

  const envLines = Array.isArray(s.env_hint) ? s.env_hint : [String(s.env_hint || '')];

  // 两条路并列摆出来，不能只给"申请 key"（2026-12-15 改）
  //   实测：用户看到"未配置"就以为搜索能力不存在，而实际上浏览器扩展
  //   的「一键发现」不需要任何 key —— 它用真实登录态在平台上换词搜索。
  //   原来的面板只列三个付费 provider，等于把唯一免费的路藏起来了。
  //   用户的原话是「特别是主动搜索功能 你好好解决我是要你实现」。
  box.innerHTML = `
    <p class="hint" style="margin-top:0">${esc(s.note || '未配置搜索 API')}</p>

    <div class="path-compare">
      <div class="path-card free">
        <div class="path-head"><b>路一 · 不需要 key</b><span class="badge ok">推荐先试</span></div>
        <p>装浏览器扩展 → 点「一键发现」。它用你已登录的 BOSS / 猎聘 / 智联，
           按「发现」页算出的关键词逐个搜索、翻页、入库。</p>
        <ul>
          <li>不花钱、不用申请任何账号</li>
          <li>能覆盖三个平台的真实岗位（这三个平台没有公开搜索 API）</li>
          <li>需要保持平台登录；全程在后台标签页跑，不抢焦点</li>
        </ul>
        <p class="hint" style="margin:0">第一次用：Chrome → 扩展程序 → 加载已解压的扩展 → 选项目里的 <code>extension/</code> 目录</p>
      </div>

      <div class="path-card paid">
        <div class="path-head"><b>路二 · 配搜索 API</b><span class="badge">可选</span></div>
        <p>配了之后，跑一轮发现时会先「搜城市里有哪些公司」，再去它们官网找岗位。
           适合找那些没在招聘平台上发帖的公司。</p>
        <p class="hint" style="margin:0">要花钱，按次计费。两家是互补的：扩展覆盖平台，API 覆盖公司官网。</p>
      </div>
    </div>

    <div class="sec-title">如果选路二：三家可选</div>
    <div class="auto-grid" style="margin-top:10px">${cards}</div>
    <div class="sec-title">配到 .env 里（任选一家）</div>
    <pre class="raw-text" style="max-height:none">${esc(envLines.join(NL))}</pre>
    <p class="hint">配置后重启服务生效。每轮最多发 ${esc(String(cap.search?.max_queries ?? 4))} 条查询。</p>`;
}

async function loadDiscover() {
  // 搜索能力先查（只读配置，不触发抓取），和来源列表并行
  loadSearchCapabilities();
  try {
    const data = await api('/api/discover/sources');
    renderDiscoverSources(data.items || []);
    const runs = await api('/api/discover/runs?limit=8');
    renderDiscoverRuns(runs.items || []);
    const last = (runs.items || [])[0];
    if (last && last.jobs_found > 0 && last.summary && last.summary.new_jobs) {
      renderDiscoverResults(last.summary);
    }
  } catch (e) {
    document.getElementById('discover-sources').innerHTML = `<div class="empty">${esc(e.message || '加载失败')}</div>`;
  }
}

function renderDiscoverSources(items) {
  document.getElementById('discover-src-count').textContent = String(items.length);
  const box = document.getElementById('discover-sources');
  if (!items.length) {
    box.innerHTML = '<div class="empty">还没有来源。用下面一行添加：公司名 + 招聘列表页地址。</div>';
    return;
  }
  box.innerHTML = items.map((s) => {
    const statusMap = { ok: ['ok', '正常'], failed: ['bad', '失败'], unsupported: ['warn', '抓不了'] };
    const st = statusMap[s.last_status] || ['', '未扫'];
    return `
    <div class="item">
      <div class="item-head">
        <strong>${esc(s.name)}</strong>
        <span class="badge ${st[0]}">${st[1]}${s.last_found != null ? ` · ${s.last_found} 条` : ''}</span>
        <label class="check" style="margin-left:auto">
          <input type="checkbox" data-src-toggle="${s.id}" ${s.enabled ? 'checked' : ''}> 启用
        </label>
      </div>
      <div class="item-meta">${esc(s.url)} · 适配器 ${esc(s.adapter || 'auto')}</div>
      ${s.last_error ? `<div class="item-meta missed">上次：${esc(s.last_error)}</div>` : ''}
      ${s.note ? `<div class="item-meta">${esc(s.note)}</div>` : ''}
    </div>`;
  }).join('');
  box.querySelectorAll('[data-src-toggle]').forEach((cb) => {
    cb.addEventListener('change', async (ev) => {
      const id = ev.currentTarget.dataset.srcToggle;
      await api(`/api/discover/sources/${id}`, {
        method: 'PUT', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: ev.currentTarget.checked }),
      }).catch((e) => setStatus('discover-status', e.message || '保存失败', 'bad'));
    });
  });
}

function renderDiscoverResults(summary) {
  const box = document.getElementById('discover-results');
  const jobs = summary.new_jobs || [];
  if (!jobs.length) {
    box.innerHTML = '<div class="empty">这一轮没有新岗位（老岗位重抓不算新）。</div>';
    return;
  }
  box.innerHTML = jobs.map((j) => `
    <div class="item">
      <div class="item-head">
        <strong>${esc(j.title)}</strong>
        ${j.urgent ? '<span class="badge bad">急招</span>' : ''}
        ${j.fresh ? '<span class="badge ok">7 天内新发布</span>' : ''}
        <button class="small" data-workbench="${j.job_id}" style="margin-left:auto">工作台</button>
      </div>
      <div class="item-meta">${esc([j.company, j.city].filter(Boolean).join(' · '))}
        ${j.published_at ? ` · 发布 ${esc(String(j.published_at).slice(0, 10))}` : ''}</div>
      ${j.url ? `<div class="item-meta"><a href="${esc(j.url)}" target="_blank" rel="noreferrer">官网详情 ↗</a></div>` : ''}
    </div>`).join('');
}

function renderDiscoverRuns(runs) {
  const box = document.getElementById('discover-runs');
  if (!runs.length) {
    box.innerHTML = '<div class="empty">还没有跑过主动发现。<br>装好浏览器扩展后，点工具栏的「求」→ 「开始发现」（网址留空即可）。</div>';
    return;
  }
  // 一行一次运行：时间 | 结果数字 | 耗时 | 状态。
  // 原来是把所有信息塞进一句 item-meta，中间用 · 分隔，
  // 5 条排下来读不出"哪次抓到了东西"。
  box.innerHTML = runs.map((r) => {
    const when = String(r.started_at || '').slice(5, 16);
    const found = r.jobs_found ?? 0;
    const isNew = r.jobs_new ?? 0;
    const dur = r.elapsed_ms ? (Math.round(r.elapsed_ms / 100) / 10) + 's' : '—';
    const fails = (r.summary && r.summary.failures) || [];
    const failed = r.error || fails.length;
    const statusCls = r.status === 'done' ? (failed ? 'warn' : 'ok') : 'bad';
    // 状态文字要说清是"全失败"还是"部分失败" ——
    // 全部 0 抓到却只标"部分失败"会让人以为还有成功的来源在抓
    const srcOk = (r.sources_checked || 0) - fails.length;
    let statusText;
    if (r.status !== 'done') statusText = '失败';
    else if (!fails.length) statusText = '成功';
    else if (srcOk <= 0) statusText = '全部失败';
    else statusText = `${fails.length} 个来源失败`;

    // 失败原因聚合成一句：网络不通 / 解析异常 / 无岗位
    // 用户最需要知道的是"为什么没抓到"，而不是"失败了"
    let reason = '';
    if (fails.length) {
      const kinds = {};
      fails.forEach((f) => {
        const why = String(f.reason || '');
        let k = why;
        if (/网络|连接|timeout|Timeout|Connect/i.test(why)) k = '网络不通';
        else if (/解析|没有内嵌/.test(why)) k = '页面结构变了';
        else if (/404|不存在/.test(why)) k = '页面不存在';
        kinds[k] = (kinds[k] || 0) + 1;
      });
      reason = Object.entries(kinds)
        .map(([k, n]) => `${k}${n > 1 ? ` ×${n}` : ''}`)
        .join('、');
    }

    const failTitle = fails
      .map((f) => (f.source || '') + ': ' + (f.reason || ''))
      .join(' / ');
    return `<div class="run-row" title="${esc(failTitle)}">
      <span class="run-time">${esc(when)}</span>
      <span class="run-bar"><i style="width:${Math.min(100, found * 4)}%"></i></span>
      <span class="run-num">${found} 抓到${isNew ? ` · ${isNew} 新` : ''}</span>
      <span class="run-dur">${dur}</span>
      <span class="run-reason">${esc(reason)}</span>
      <span class="badge ${statusCls}">${statusText}</span>
    </div>`;
  }).join('');
}

/* ---------- 后台任务（P1.3：Postgres 队列 + worker） ----------
   简历解析 / 主动发现 / 匹配重建都在这里可见、可取消。
   轮询只在面板打开时进行（3 秒），关掉面板就停，不空转。 */
let tasksPollTimer = null;

const TASK_STATUS_META = {
  pending: ['', '排队中'], running: ['ok', '执行中'], done: ['', '完成'],
  failed: ['bad', '失败'], cancelled: ['', '已取消'],
};
const TASK_TYPE_LABEL = {
  parse_resume: '简历解析', discover_run: '主动发现', match_rebuild: '匹配重建',
};

async function loadTasks() {
  try {
    const d = await api('/api/tasks?limit=15');
    renderTasks(d.items || []);
    document.getElementById('tasks-status').textContent =
      `执行中 ${d.running} · 排队 ${d.pending}`;
    const viewActive = document.querySelector('.view.active')?.id === 'view-radar';
    if (!viewActive) return;  // 离开发现页就停止轮询，不后台空转
    clearTimeout(tasksPollTimer);
    tasksPollTimer = setTimeout(loadTasks, 3000);
  } catch (e) {
    document.getElementById('tasks-list').innerHTML = `<div class="empty">${esc(e.message || '加载失败')}</div>`;
  }
}

/** 任务已跑多久：优先 started_at，未开始则久 0 */
function taskElapsed(t) {
  const start = t.started_at || t.created_at;
  if (!start) return '';
  const end = t.finished_at ? new Date(t.finished_at) : new Date();
  const ms = end - new Date(start);
  if (!Number.isFinite(ms) || ms < 0) return '';
  return fmtDuration(ms);
}

/** 预计还要多久：用「已跑时间 ÷ 已完成比例」外推，只在有明确 3/10 时给 */
function taskEta(t) {
  if (t.status !== 'running') return '';
  const m = /(\d+)\s*\/\s*(\d+)/.exec(t.progress || '');
  if (!m) return '';
  const done = Number(m[1]);
  const total = Number(m[2]);
  if (!done || !total || done >= total) return '';
  const start = t.started_at || t.created_at;
  if (!start) return '';
  const perItem = (Date.now() - new Date(start)) / done;
  return fmtDuration(perItem * (total - done));
}

function renderTasks(items) {
  const box = document.getElementById('tasks-list');
  if (!items.length) {
    box.innerHTML = '<div class="empty">还没有后台任务。上传简历或点「现在搜一轮」后，这里能看到执行进度。</div>';
    return;
  }
  box.innerHTML = items.map((t) => {
    const meta = TASK_STATUS_META[t.status] || ['', t.status];
    const canCancel = t.status === 'pending' || t.status === 'running';
    const when = (t.created_at || '').slice(5, 16);

    // 长任务的三个问题：跑了多久 / 到哪一步 / 还要多久。
    // 后端 task_queue 本来就存了 started_at / finished_at，之前只在界面上
    // 显示了 created_at —— 用户看不到跑了多久，更看不到还剩多少。
    const elapsed = taskElapsed(t);
    const eta = taskEta(t);
    const timing = [
      elapsed ? `已跑 ${elapsed}` : '',
      eta ? `预计还要 ${eta}` : '',
    ].filter(Boolean).join(' · ');

    // 批量定制能算出更精确的"第几个"：progress 里带 3/10
    const stepMatch = /(\d+)\s*\/\s*(\d+)/.exec(t.progress || '');
    const barPct = t.status === 'done' ? 100
      : stepMatch ? Math.round((Number(stepMatch[1]) / Number(stepMatch[2])) * 100)
      : null;

    return `
    <div class="item">
      <div class="item-head">
        <strong>${esc(TASK_TYPE_LABEL[t.type] || t.type)} #${t.id}</strong>
        <span class="badge ${meta[0]}">${meta[1]}${t.attempts > 1 ? ` · 第 ${t.attempts} 次尝试` : ''}</span>
        ${timing ? `<span class="task-timing">${esc(timing)}</span>` : ''}
        ${canCancel ? `<button class="small" data-task-cancel="${t.id}" style="margin-left:auto">取消</button>` : ''}
      </div>
      ${barPct != null && t.status !== 'done' && t.status !== 'failed'
        ? `<div class="task-bar"><i style="width:${barPct}%"></i></div>` : ''}
      ${t.progress ? `<div class="item-meta">${esc(t.progress)}</div>` : ''}
      ${t.error ? `<div class="item-meta missed">${esc(t.error)}</div>` : ''}
      <div class="item-meta">${esc(when)}</div>
    </div>`;
  }).join('');
  box.querySelectorAll('[data-task-cancel]').forEach((btn) => {
    btn.addEventListener('click', async () => {
      await withLoading(btn, '…', async () => {
        const r = await api(`/api/tasks/${btn.dataset.taskCancel}/cancel`, { method: 'POST' });
        toast(r.ok ? '已取消' : (r.reason || '无法取消'));
        loadTasks();
      });
    });
  });
}

document.getElementById('btn-tasks-refresh')?.addEventListener('click', loadTasks);
document.querySelector('#tasks-panel details')?.addEventListener('toggle', (ev) => {
  clearTimeout(tasksPollTimer);
  if (ev.currentTarget.open) loadTasks();
});

document.getElementById('discover-add-btn')?.addEventListener('click', async () => {
  const name = document.getElementById('discover-add-name').value.trim();
  const url = document.getElementById('discover-add-url').value.trim();
  if (!name || !url) { setStatus('discover-status', '公司名和地址都要填', 'bad'); return; }
  try {
    await api('/api/discover/sources', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ name, url }),
    });
    document.getElementById('discover-add-name').value = '';
    document.getElementById('discover-add-url').value = '';
    setStatus('discover-status', '已添加');
    loadDiscover();
  } catch (e) {
    setStatus('discover-status', e.message || '添加失败', 'bad');
  }
});

document.getElementById('discover-run-btn')?.addEventListener('click', async () => {
  if (discoverState.running) return;
  const btn = document.getElementById('discover-run-btn');
  const prog = document.getElementById('discover-progress');
  const status = document.getElementById('discover-status');
  discoverState.running = true;
  btn.disabled = true;
  prog.hidden = false;
  const steps = [];
  const paint = (running, last) => {
    prog.innerHTML = steps.map((s) => `<div class="item-meta">· ${esc(s)}</div>`).join('')
      + (running ? `<div class="item-meta missed">… ${esc(last || '')}</div>` : '');
  };
  paint(true, '连接后端…');
  try {
    const resp = await fetch('/api/discover/run', { method: 'POST' });
    if (!resp.ok || !resp.body) {
      const detail = await resp.json().catch(() => ({}));
      throw new Error(detail.detail || `服务异常（${resp.status}）`);
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let doneFlag = false;
    while (!doneFlag) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      let idx;
      while ((idx = buf.indexOf('\n\n')) >= 0) {
        const frame = buf.slice(0, idx).trim();
        buf = buf.slice(idx + 2);
        if (!frame.startsWith('data:')) continue;
        const evt = JSON.parse(frame.slice(5).trim());
        if (evt.type === 'step') {
          steps.push(evt.label);
          paint(true, '');
        } else if (evt.type === 'done') {
          doneFlag = true;
          discoverState.lastSummary = evt.summary;
          paint(false, '');
          renderDiscoverResults(evt.summary);
          setStatus('discover-status',
            `新增 ${evt.summary.jobs_new} / 抓到 ${evt.summary.jobs_found} · 失败来源 ${(evt.summary.failures || []).length}`,
            evt.summary.jobs_new ? 'ok' : '');
          loadDiscover();
        } else if (evt.type === 'error') {
          throw new Error(evt.message || '发现轮失败');
        }
      }
    }
  } catch (e) {
    prog.innerHTML = `<div class="empty" style="color:var(--danger)">${esc(e.message || '失败')}</div>`;
    setStatus('discover-status', e.message || '失败', 'bad');
  } finally {
    discoverState.running = false;
    btn.disabled = false;
    // 完成后的执行 trace 保留在页面上（使用模拟的反馈：3 秒自动收起让人错过过程）。
    // 下一次点击「现在搜一轮」时 paint() 会自然重置内容
  }
});

/* ---------- 导出文件自检（ATS） ----------
   这份检查回答的是"招聘系统能不能读出来"，不是"写得好不好"。
   所以每一项都必须给出具体成因（邮箱读不到 / 日期用了长横线），
   而不是打一个分 —— 打分没法指导下一步动作。 */

const ATS_TAG = {
  pass: ['ok', '通过'],
  warn: ['warn', '注意'],
  fail: ['bad', '未通过'],
  skip: ['', '跳过'],
};

function renderAts(ats) {
  if (!ats || !(ats.checks || []).length) return '';
  const c = ats.counts || {};
  const cut = ats.cut_candidates || [];
  const tone = c.fail ? 'bad' : c.warn ? 'warn' : 'ok';
  const head = [
    `${c.pass || 0} 项通过`,
    c.warn ? `${c.warn} 项注意` : '',
    c.fail ? `${c.fail} 项未通过` : '',
  ].filter(Boolean).join(' · ');

  return `
    <div class="ats-box ${tone}">
      <div class="ats-head">
        <b>导出文件自检</b>
        <span>${head}</span>
      </div>
      <ul class="ats-list">
        ${(ats.checks || []).map((k) => {
          const tag = ATS_TAG[k.level] || ['', ''];
          return `<li class="ats-row">
            <span class="ats-tag ${tag[0]}">${tag[1]}</span>
            <b>${esc(k.title)}</b>
            <span class="ats-detail">${esc(k.detail)}</span>
          </li>`;
        }).join('')}
      </ul>
      ${cut.length ? `
        <div class="ats-cut">
          <div class="sec-title">预计超过两页 — 按"删了损失最小"排的前 ${cut.length} 段</div>
          <p class="ats-cut-note">按板块顺序从最旧的经历砍会删错：一条旧经历如果命中岗位关键词，
            比一条新的、但没提到任何要求的更该留。所以这里按"与岗位的相关性 + 是否与别处重复"排。</p>
          ${cut.map((x, i) => `<div class="ats-cut-row">
            <span class="ats-cut-idx">${i + 1}</span>
            <div><div class="ats-cut-text">${esc(x.text)}</div>
            <div class="ats-cut-why">${esc(x.why)}</div></div>
          </div>`).join('')}
        </div>` : ''}
      <p class="ats-note">检查的是这份导出的文件，不是原简历。改完在 Word 里再存一次后，可以重新点开确认。</p>
    </div>`;
}

/* ---------- 投递之后：该催谁 + 分数准不准 ---------- */

async function loadAfterPanel() {
  const box = document.getElementById('radar-followups');
  const cal = document.getElementById('radar-calibration');
  const cnt = document.getElementById('radar-after-count');
  if (!box) return;
  if (cnt) cnt.textContent = '加载中…';
  try {
    const [f, c] = await Promise.all([
      api('/api/applications/followups'),
      api('/api/applications/calibration'),
    ]);
    box.innerHTML = renderFollowups(f);
    if (cal) cal.innerHTML = renderCalibration(c);
    if (cnt) cnt.textContent = f.count ? `${f.count} 个该催` : '';
  } catch (err) {
    box.innerHTML = `<div class="empty">加载失败：${esc(err.message || err)}</div>`;
    if (cnt) cnt.textContent = '';
  }
}

function renderFollowups(d) {
  const items = d.items || [];
  if (!items.length) {
    return `<div class="empty">没有需要催的岗位。投出去 ${d.days || 10} 天还没有任何 HR 消息时，这里会列出来。</div>`;
  }
  return `
    <div class="follow-list">
      ${items.map((x) => `
        <div class="follow-row">
          <div class="follow-main">
            <div class="follow-title">${esc(x.title || '未命名岗位')}${x.company ? ` · ${esc(x.company)}` : ''}</div>
            <div class="follow-meta">已等 <b>${x.quiet_days}</b> 天 · ${
              x.never_replied ? '对方一句话都没回' : '聊过之后就没动静了'
            }${x.url ? ` · <a class="jd-link" href="${esc(x.url)}" target="_blank" rel="noreferrer">原站 ↗</a>` : ''}</div>
          </div>
          <button class="small" data-workbench="${x.job_id}">看看记录</button>
        </div>`).join('')}
    </div>
    ${d.hint ? `<p class="hint" style="margin-top:10px">${esc(d.hint)}</p>` : ''}`;
}

function renderCalibration(d) {
  const v = d.verdict || {};
  const buckets = d.buckets || [];
  const tone = v.level === 'bad' ? 'bad' : v.level === 'ok' ? 'ok' : '';
  if (!d.total_applied) {
    return `<div class="cal-box">
      <div class="cal-head"><b>打分准不准</b><span>还没有投递记录</span></div>
      <p class="cal-note">这里会把"当时给的分数"和"后来有没有回音"放在一起看。要它有意义，得先真的投几家，
        并且让扩展把 HR 的回复同步进来。</p>
    </div>`;
  }
  const rows = buckets.map((b) => {
    const rate = b.rate == null ? null : Math.round(b.rate * 100);
    return `<div class="cal-row">
      <span class="cal-label">${esc(b.label)}</span>
      <div class="cal-bar"><i style="width:${rate == null ? 0 : Math.max(rate, 2)}%"></i></div>
      <span class="cal-num">${b.enough ? `${b.replied}/${b.applied} 有回音` : b.applied ? `${b.applied} 家（样本不足）` : '—'}</span>
    </div>`;
  }).join('');

  return `<div class="cal-box ${tone}">
    <div class="cal-head"><b>打分准不准</b><span>${d.matched} 个岗位有可对照的分数</span></div>
    ${rows}
    <p class="cal-verdict ${tone}">${esc(v.text || '')}</p>
    <p class="cal-note">${esc(d.note || '')}</p>
  </div>`;
}

async function checkHealth() {
  const node = document.getElementById('health');
  try {
    const data = await api('/health');
    if (!data.db) {
      node.textContent = '数据库不可用';
      node.className = 'health bad';
      node.title = '本地 Postgres 没起来，重启 start.bat 试试';
    } else if (!data.llm_configured) {
      node.textContent = '缺模型密钥';
      node.className = 'health bad';
      node.title = '在 .env 里填 DEEPSEEK_API_KEY 才能抽取和改写';
    } else {
      node.textContent = '本地就绪';
      node.className = 'health ok';
      node.title = '本地服务已连接 · 数据不出本机';
    }
  } catch {
    node.textContent = '服务未连接';
    node.className = 'health bad';
    node.title = '本地服务没响应，双击 start.bat 启动';
  }
}

// 构建标记：左下角只显示简短版本号，完整的构建标记放进 title。
// 之前把「2026-10-26a · 一键发现 + 消息监控」整行铺在侧栏底部，
// 看起来像调试输出漏到了界面上；但它确实有用 ——
// 改完样式后分不清"没生效"和"没刷新"时，靠它一眼确认。
const APP_VERSION = 'v0.15.0';
const BUILD_TAG = '2026-10-29b · 方向不匹配输出结构';
const buildTagEl = document.getElementById('build-tag');
if (buildTagEl) {
  buildTagEl.textContent = `${APP_VERSION} · 本地`;
  buildTagEl.title = `${BUILD_TAG} · 数据不出本机`;
}

checkHealth();

// 首次使用引导：讲清"不装扩展也能用"，只提示一次。
// 为什么要在界面里说这件事：扩展要开开发者模式加载，很多人到这一步就放弃了，
// 而实际上粘贴 JD 就能走完全流程。不说明的话，用户会以为这东西必须装扩展。
(function initOnboard() {
  const KEY = 'jobpilot-onboard-jobs-v1';
  const box = document.getElementById('jobs-onboard');
  const btn = document.getElementById('btn-onboard-ok');
  if (!box || !btn) return;
  try {
    if (localStorage.getItem(KEY) === '1') return;
  } catch {
    // 隐私模式禁用 localStorage 时照常显示，只是记不住"已读"
  }
  box.hidden = false;
  btn.addEventListener('click', () => {
    box.hidden = true;
    try {
      localStorage.setItem(KEY, '1');
    } catch {
      /* 存不了就算了 */
    }
  });
})();

// 视图恢复必须独立于数据加载：之前挂在 Promise.all().then() 里，
// 链条里任何一步抛错就整段不执行，用户点「工作台」看到的还是简历页，
// 而且控制台没有任何提示，完全查不出来。
const initialView = (location.hash || '').replace('#', '');
if (initialView) activateView(initialView);
// 深链接进入时要触发该视图的加载逻辑。原来只处理了 radar ——
// 刷新在 #review 上时"学习优先级"永远停在"加载中"（实测踩到）。
// 这里与下面 hashchange 里的分支保持一致。
if (initialView === 'home' || !initialView) loadHome();
if (initialView === 'radar') enterRadar();
if (initialView === 'review') loadGapPriority();
if (initialView === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }

// hash 变化也要跟：用户点浏览器后退/前进、或手动改地址栏时，视图跟着走。
// 没有这一行，#radar 深链接在已加载页面上不生效（使用模拟发现的盲区）
//
// 未知视图名回首页（2026-12-15 第二轮修）
//   原来 `if (v && VIEWS.includes(v))` 之外什么都不做 —— 用户手改地址栏成
//   #discover（页面标签上写的名字是"发现"，而内部 id 是 radar）时，
//   页面**停在原地一动不动**，看起来像卡死了。你不知道是名字写错还是系统坏了。
//   现在：认不出的名字直接跳 home，地址栏同步纠正，用户能看出"这个名字不存在"。
window.addEventListener('hashchange', () => {
  const v = (location.hash || '').replace('#', '');
  if (!v) return;
  if (!VIEWS.includes(v)) {
    location.hash = 'home';
    return;
  }
  activateView(v);
  if (v === 'home') loadHome();
  if (v === 'radar') enterRadar();
  if (v === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }
  if (v === 'review') loadGapPriority();
});

// 首屏先铺骨架屏，再拉数据。
// 直接等 fetch 的话，用户会看到约 100ms 的空白 + 一次布局跳动；
// 骨架屏把这段时间变成"内容正在成形"，感知等待更短
showSkeleton(document.getElementById('resume-list'), 4);
showSkeleton(document.getElementById('job-list'), 5);

loadResumes().then(fillWorkbenchSelects).catch(() => {});
loadJobs()
  .then(() => {
    fillWorkbenchSelects();
    if (initialView === 'workbench') loadWorkbenchStats();
  })
  .catch(() => {});

// 首屏卡片纳入滚动揭示观察
observeReveal();
