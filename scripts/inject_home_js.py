"""把概览页的 JS 注入 app.js。

单独写成脚本而不是 heredoc，因为注入内容是含模板字符串的大段 JS，
shell 的 heredoc 会把 ${...} 和反引号当成自己的语法解析。

用法：python scripts/inject_home_js.py
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "backend" / "static" / "app.js"

HOME_JS = r'''/* ---------- 概览 ---------- */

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

'''

ANCHOR = "/* ---------- 简历 ---------- */"


def main() -> None:
    s = APP_JS.read_text(encoding="utf-8")
    if "function loadHome(" in s:
        print("已注入过，跳过")
        return
    s = s.replace(
        "const VIEWS = ['resumes', 'jobs', 'radar', 'match', 'workbench', 'review', 'chat'];",
        "const VIEWS = ['home', 'resumes', 'jobs', 'radar', 'match', 'workbench', 'review', 'chat'];",
        1,
    )
    s = s.replace(
        """if (initialView === 'radar') enterRadar();
if (initialView === 'review') loadGapPriority();
if (initialView === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }""",
        """if (initialView === 'home' || !initialView) loadHome();
if (initialView === 'radar') enterRadar();
if (initialView === 'review') loadGapPriority();
if (initialView === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }""",
        1,
    )
    s = s.replace(
        """    if (v === 'radar') enterRadar();
    if (v === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }""",
        """    if (v === 'home') loadHome();
    if (v === 'radar') enterRadar();
    if (v === 'workbench') { fillWorkbenchSelects(); loadWorkbenchStats(); }""",
        1,
    )
    s = s.replace(
        """    if (tab.dataset.view === 'radar') enterRadar();
    if (tab.dataset.view === 'review') loadGapPriority();""",
        """    if (tab.dataset.view === 'home') loadHome();
    if (tab.dataset.view === 'radar') enterRadar();
    if (tab.dataset.view === 'review') loadGapPriority();""",
        1,
    )
    s = s.replace(ANCHOR, HOME_JS + ANCHOR, 1)
    APP_JS.write_text(s, encoding="utf-8")
    print("概览页 JS 已注入")


if __name__ == "__main__":
    main()
