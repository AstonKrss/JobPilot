/**
 * 后台代理：所有发往后端的请求都从这里走。
 *
 * 为什么不能让 content script 直接请求
 *   招聘网站是 https，而本地后端是 http://127.0.0.1:8000。
 *   从 https 页面里发起 http 请求属于混合内容，浏览器会直接拦截，请求根本到不了后端。
 *   service worker 有独立的执行上下文，不受页面混合内容策略约束，
 *   加上 manifest 里声明了 host_permissions，跨域请求才是可行的。
 *   这不是代码洁癖，是唯一能通的路径。
 */

const DEFAULT_BASE = 'http://127.0.0.1:8000';

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message || message.type !== 'api') return undefined;

  (async () => {
    try {
      const stored = await chrome.storage.local.get('baseUrl');
      const base = (stored.baseUrl || DEFAULT_BASE).replace(/\/+$/, '');
      const url = base + message.path;

      const init = { method: message.method || 'GET' };
      if (message.body !== undefined) {
        init.headers = { 'Content-Type': 'application/json' };
        init.body = JSON.stringify(message.body);
      }

      const resp = await fetch(url, init);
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
        const detail = data && data.detail !== undefined ? data.detail : `HTTP ${resp.status}`;
        sendResponse({
          ok: false,
          error: typeof detail === 'string' ? detail : JSON.stringify(detail),
        });
        return;
      }
      sendResponse({ ok: true, data });
    } catch (err) {
      // 连不上本地服务是最常见的情况（后端没启动），要把话说清楚
      sendResponse({
        ok: false,
        error: '无法连接本地后端，请确认服务已启动（scripts/start-api.bat）',
      });
    }
  })();

  // 返回 true 表示会异步调用 sendResponse，否则通道会被提前关闭
  return true;
});

/* ---------- 自动发现新岗位 ----------
 *
 * 做法：定时开一个「后台标签页」打开用户配置的搜索结果页 → 让页面里的
 * content script 抓列表 → 逐条入库 → 统计新增 → 通知 → 关掉标签。
 *
 * 为什么必须用真实标签页而不是 fetch：
 *   这些平台是纯客户端渲染，fetch 回来的是空壳；而且登录态在标签页里才有。
 *   绕开这两点的唯一办法就是真的把页面打开一次。
 *
 * 代价必须说清楚（界面上也要写）：
 *   1. 每 2 小时会在后台开一个标签（不抢焦点），几十秒后自动关闭
 *   2. 需要保持登录，否则抓到 0 条 —— 不报错，只是没收获
 *   3. 只抓首屏卡片摘要（digest），完整 JD 仍要手动点开
 */

const WATCH_ALARM = 'watch-new-jobs';
const WATCH_PERIOD_MIN = 120;
const WATCH_BATCH = 20;

function guessSource(url) {
  const u = String(url || '').toLowerCase();
  if (u.includes('zhipin.com')) return 'boss';
  if (u.includes('liepin.com')) return 'liepin';
  if (u.includes('zhaopin.com') || u.includes('zhaopin.cn')) return 'zhaopin';
  return 'manual';
}

async function backendCall(path, method, body) {
  const stored = await chrome.storage.local.get('baseUrl');
  const base = (stored.baseUrl || DEFAULT_BASE).replace(/\/+$/, '');
  const init = { method: method || 'GET' };
  if (body !== undefined) {
    init.headers = { 'Content-Type': 'application/json' };
    init.body = JSON.stringify(body);
  }
  const resp = await fetch(base + path, init);
  if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
  return resp.json();
}

/** 等标签页加载完，再额外给 1.2 秒让 SPA 把卡片渲染出来。 */
function waitForComplete(tabId, timeoutMs = 25000) {
  return new Promise((resolve) => {
    const started = Date.now();
    const timer = setInterval(async () => {
      try {
        const tab = await chrome.tabs.get(tabId);
        if (tab.status === 'complete') {
          clearInterval(timer);
          setTimeout(resolve, 1200);
          return;
        }
      } catch {
        clearInterval(timer);
        resolve();
        return;
      }
      if (Date.now() - started > timeoutMs) {
        clearInterval(timer);
        resolve();
      }
    }, 300);
  });
}

async function scanWatchPage(force = false) {
  const conf = await chrome.storage.local.get(['watchUrl', 'watchOn']);
  // force：用户点「立即扫一次」时不受定时开关限制 —— 否则会得到一个
  // "被跳过"的提示，而他明明刚点了按钮，这种体验最容易被当成坏了
  if ((!conf.watchOn && !force) || !conf.watchUrl) return { skipped: true };

  let tabId = null;
  try {
    const tab = await chrome.tabs.create({ url: conf.watchUrl, active: false });
    tabId = tab.id;
    await waitForComplete(tabId);

    const listing = await chrome.tabs
      .sendMessage(tabId, { type: 'scrape-list', count: WATCH_BATCH })
      .catch(() => null);

    if (!listing || !listing.ok || !(listing.items || []).length) {
      await chrome.storage.local.set({
        watchLast: {
          at: Date.now(),
          added: 0,
          total: 0,
          note: '页面没解析出岗位（可能未登录，或平台改版了选择器）',
        },
      });
      return { added: 0, total: 0 };
    }

    let added = 0;
    for (const item of listing.items) {
      try {
        const res = await backendCall('/api/jobs/ingest', 'POST', {
          source: item.source || guessSource(conf.watchUrl),
          raw_text: item.raw_text,
          url: item.url,
          source_job_id: item.source_job_id,
          detail_level: 'digest',
        });
        if (res && res.is_new) added += 1;
      } catch {
        // 单条失败不影响整批：平台字段偶尔会缺，跳过即可
      }
    }

    await chrome.storage.local.set({
      watchLast: { at: Date.now(), added, total: listing.items.length },
    });

    if (added > 0) {
      chrome.notifications.create(`new-jobs-${Date.now()}`, {
        type: 'basic',
        iconUrl: 'icon128.png',
        title: `发现 ${added} 个新岗位`,
        message: '已经入库，去「匹配」页跑一次就能看到结论',
      });
    }
    return { added, total: listing.items.length };
  } catch (err) {
    await chrome.storage.local.set({
      watchLast: { at: Date.now(), added: 0, note: String(err && err.message ? err.message : err) },
    });
    return { added: 0, error: String(err) };
  } finally {
    if (tabId !== null) {
      chrome.tabs.remove(tabId).catch(() => {});
    }
  }
}

/* ---------- 批量采集（雷达用） ----------
 *
 * 输入是"用户自己搜好的一个结果页 URL"，输出是翻了 N 页拿到的一批卡片摘要。
 * 不做 URL 拼接：平台的搜索参数带一次性签名，硬拼出来的链接经常只是
 * 重复返回第一页 —— 表现成"抓了一堆重复岗位"，排查方向会被带偏。
 *
 * 每页之间靠 DOM 指纹判断翻页是否成功，而不是固定 sleep：
 * sleep 短了会重复提交同一页，长了整轮采集慢得离谱。
 */

const CRAWL_MAX_PAGES = 5;
const CRAWL_PER_PAGE = 30; // 无限滚动时一次能看到累计的全部卡片，seenJobs 负责去重

function sleep(ms) {
  return new Promise((r) => setTimeout(r, ms));
}

async function waitForPageChange(tabId, beforeFirst, timeoutMs = 12000, beforeCount = null) {
  const started = Date.now();
  while (Date.now() - started < timeoutMs) {
    await sleep(700);
    const sig = await chrome.tabs.sendMessage(tabId, { type: 'page-signature' }).catch(() => null);
    if (!sig || !sig.ok) continue;
    // 首条卡片变了就算翻页成功。有些平台是整页刷新，href 也会变，任一即可
    if (sig.first && sig.first !== beforeFirst) return true;
    // 无限滚动：首条不变，但卡片数变多了
    if (beforeCount != null && sig.count > beforeCount) return true;
  }
  return false;
}

/** 抓当前页的卡片并入库。返回本页新增数与卡片数。 */
async function ingestPage(tabId, source, seenJobs) {
  const listing = await chrome.tabs
    .sendMessage(tabId, { type: 'scrape-list', count: CRAWL_PER_PAGE })
    .catch(() => null);
  if (!listing || !listing.ok || !(listing.items || []).length) {
    return { ok: false, cards: 0, added: 0 };
  }

  let added = 0;
  for (const item of listing.items) {
    const key = item.source_job_id || item.url;
    // 跨页去重。平台的推荐位会把同一岗位放到第 2、3 页，
    // 不去重的话一次采集能提交三遍同一份 JD，还会占掉后面的真实新岗位名额
    if (!key || seenJobs.has(key)) continue;
    seenJobs.add(key);
    try {
      const res = await backendCall('/api/jobs/ingest', 'POST', {
        source: item.source || source,
        raw_text: item.raw_text,
        url: item.url,
        source_job_id: item.source_job_id,
        detail_level: 'digest',
      });
      if (res && res.is_new) added += 1;
    } catch {
      // 单条失败不中断整批：平台字段偶尔缺，跳过即可
    }
  }
  return { ok: true, cards: listing.items.length, added };
}

/**
 * 在已经打开的标签页上翻页抓取。
 *
 * 抽成独立函数是因为现在有两个入口：手动「批量采集」和一键发现的多关键词循环。
 * 两处各写一份翻页逻辑，改了一处忘另一处，表现就是"手动能抓、一键发现抓不到"。
 */
async function crawlPagesOnTab(tabId, pages, source, onProgress) {
  const total = Math.max(1, Math.min(Number(pages) || 1, CRAWL_MAX_PAGES));
  const seenJobs = new Set();
  let added = 0;
  let scanned = 0;
  let donePages = 0;
  let note = '';

  for (let page = 1; page <= total; page += 1) {
    const res = await ingestPage(tabId, source, seenJobs);
    if (!res.ok) {
      note = page === 1
        ? '第一页就没解析出岗位：可能没登录，或平台改版了卡片选择器'
        : '这一页没有岗位，提前结束';
      break;
    }

    donePages = page;
    scanned += res.cards;
    added += res.added;
    if (onProgress) onProgress({ page, pages: total, added, scanned });

    // 这一页一条新的都没有，说明已经翻出了重复内容，没必要继续
    if (res.added === 0 && page > 1) {
      note = `第 ${page} 页全是已入库岗位，提前结束`;
      break;
    }
    if (page === total) break;

    const before = await chrome.tabs
      .sendMessage(tabId, { type: 'page-signature' })
      .catch(() => null);
    let next = await chrome.tabs
      .sendMessage(tabId, { type: 'goto-next-page' })
      .catch(() => null);
    // 兜底（2026-12-16 加强）：页面被判为隐藏时，把**这个 tab 所在的窗口**切到最前面重试。
    //
    //   旧版只看全局 apWindowId —— 而新流程（axRun）里 axTab 可能来自上一次
    //   非可见动作（补全/打招呼）留下的后台标签（chrome.tabs.create active:false，
    //   在用户主窗口里），apWindowId 为 null，兜底整个被跳过。
    //   实测：「佛山「AI Agent 实习」新增 1/15（页面在后台被隐藏）」四个词全部
    //   卡在第一页 —— 兜底没生效的原因就是这个。
    //   现在直接从 tab 反查它的 windowId，不依赖 apWindowId；最多试 2 次。
    for (let attempt = 0; attempt < 2; attempt += 1) {
      if (!next || next.ok || !/隐藏/.test(next.reason || '')) break;
      const tabInfo = await chrome.tabs.get(tabId).catch(() => null);
      const wid = tabInfo && tabInfo.windowId;
      if (wid != null) {
        await chrome.windows.update(wid, { focused: true, state: 'normal' }).catch(() => {});
      }
      await chrome.tabs.update(tabId, { active: true }).catch(() => {});
      await sleep(2000 + attempt * 1500);   // 等 visibilityState 真变回 visible
      next = await chrome.tabs.sendMessage(tabId, { type: 'goto-next-page' }).catch(() => null);
    }
    if (next && next.ok) note = note || '';
    if (!next || !next.ok) {
      note = (next && next.reason) || '翻页失败，已抓到的部分不受影响';
      break;
    }
    const changed = await waitForPageChange(
      tabId, before && before.ok ? before.first : '', 12000,
      next.scrolled ? next.before : null,
    );
    if (!changed) {
      note = next.scrolled ? '滚到底没有加载出更多岗位（已到末尾）' : '点击下一页后页面没有变化，可能被登录墙拦住了';
      break;
    }
  }

  return { added, scanned, pages: donePages, total, note };
}

async function crawlSearch(startUrl, pages, onProgress) {
  let tabId = null;
  try {
    tabId = await apVisibleTab(startUrl);
    await waitForComplete(tabId, 30000);
    const result = await crawlPagesOnTab(tabId, pages, guessSource(startUrl), onProgress);

    await chrome.storage.local.set({ crawlLast: { at: Date.now(), ...result, url: startUrl } });
    if (result.added > 0) {
      chrome.notifications.create(`crawl-${Date.now()}`, {
        type: 'basic',
        iconUrl: 'icon128.png',
        title: `批量采集：新增 ${result.added} 个岗位`,
        message: `翻了 ${result.pages} 页，扫描 ${result.scanned} 条。去「发现」页重新扫描一次雷达`,
      });
    }
    return result;
  } catch (err) {
    return { added: 0, scanned: 0, pages: 0, total: 0, note: String(err) };
  } finally {
    if (tabId !== null) chrome.tabs.remove(tabId).catch(() => {});
  }
}

/**
 * 一键发现：按后端算出的搜索计划，在同一个标签页里换关键词逐个搜索 + 翻页。
 *
 * 为什么不拼搜索结果 URL：各平台的搜索参数（query key、城市码、筛选位、
 * 一次性签名）拼错的表现是"打开了一个正常页面，但结果和你搜的词无关" ——
 * 看起来像抓取坏了，实际是搜索没生效，排查方向会被带偏。
 * 在搜索框里打字是真人做的事，参数由平台自己处理。
 *
 * 关键词数量默认 3 个：每个词要翻 2-3 页、每次大概 20-40 秒。
 * 轮着来 5 个词就是五分钟，用户会以为卡死。宁可少而快，多搜几次。
 */
async function discoverAll(startUrl, pages, maxKeywords = 3) {
  let plan;
  try {
    plan = await backendCall('/api/radar/plan', 'GET');
  } catch {
    return { added: 0, keywords: 0, note: '后端没响应，先启动本地服务（start.bat）' };
  }
  const keywords = (plan.keywords || []).slice(0, maxKeywords).map((k) => k.q).filter(Boolean);
  if (!keywords.length) {
    return { added: 0, keywords: 0, note: '搜索计划里没有关键词，先去「发现」页看看简历技能是否抽全' };
  }

  // 没给起点 URL 时，用后端算出的 seed_urls 自己挑一个（用户不用先自己搜一次）。
  // 优先 BOSS（城市码最稳、列表页结构最规整），没有再退回第一个可用的。
  if (!startUrl) {
    const seeds = plan.seed_urls || [];
    const pick = seeds.find((s) => s.platform === 'boss') || seeds[0];
    if (!pick) {
      return {
        added: 0, keywords: 0,
        note: '后端没给出可用的起点页（城市可能不在支持列表里）。去「发现」页把城市改成深圳/广州/北京等，或手动粘一个搜索结果页网址',
      };
    }
    startUrl = pick.url;
  }

  let tabId = null;
  let added = 0;
  let scanned = 0;
  const done = [];
  const notes = [];

  try {
    const tab = await chrome.tabs.create({ url: startUrl, active: false });
    tabId = tab.id;
    await waitForComplete(tabId, 30000);
    const source = guessSource(startUrl);

    for (const keyword of keywords) {
      const before = await chrome.tabs
        .sendMessage(tabId, { type: 'page-signature' })
        .catch(() => null);

      const applied = await chrome.tabs
        .sendMessage(tabId, { type: 'search-keyword', keyword })
        .catch(() => null);
      if (!applied || !applied.ok) {
        notes.push((applied && applied.reason) || `「${keyword}」搜索没能执行`);
        break;
      }

      let changed = await waitForPageChange(
        tabId, before && before.ok ? before.first : '', 15000,
      );
      if (!changed) {
        // 回车没生效时补一次点搜索按钮 —— 有的站只认按钮点击
        await chrome.tabs.sendMessage(tabId, { type: 'click-search' }).catch(() => null);
        changed = await waitForPageChange(
          tabId, before && before.ok ? before.first : '', 12000,
        );
      }
      if (!changed) {
        // 页面没变有两种可能：搜索没生效，或者这个词本来就搜不到新东西。
        // 无论哪种，把当前页抓一遍都不亏（可能是第一个词，页面本来就是它的结果）
        notes.push(`「${keyword}」搜索后页面没变化，抓到的是当前页内容`);
      }

      const res = await crawlPagesOnTab(tabId, pages, source);
      added += res.added;
      scanned += res.scanned;
      done.push({ keyword, added: res.added, scanned: res.scanned, pages: res.pages });
      if (res.note) notes.push(`「${keyword}」：${res.note}`);
    }

    const result = {
      added, scanned, keywords: done.length, done, total: keywords.length,
      note: notes.join('；'),
    };
    await chrome.storage.local.set({ discoverLast: { at: Date.now(), ...result, url: startUrl } });
    if (added > 0) {
      chrome.notifications.create(`discover-${Date.now()}`, {
        type: 'basic',
        iconUrl: 'icon128.png',
        title: `一键发现：新增 ${added} 个岗位`,
        message: `跑了 ${done.length} 个关键词，扫描 ${scanned} 条。去「发现」页重新扫描雷达`,
      });
    }
    return result;
  } catch (err) {
    return { added, scanned, keywords: done.length, done, total: keywords.length, note: String(err) };
  } finally {
    if (tabId !== null) chrome.tabs.remove(tabId).catch(() => {});
  }
}

/* ---------- HR 消息监控 ----------
 *
 * 后台定时开一个标签页打开聊天页 → 让 chat.js 抓未读会话 → 上报 → 关标签。
 *
 * 关键取舍：不开标签页就抓不到。
 *   平台的消息在登录态 + 客户端渲染之后的 DOM 里，没有可用的接口能直接拉。
 *   所以"监控"的真实代价是每隔一段时间开一个后台标签（不抢焦点，几十秒后关）。
 *   用户必须知道这一点，否则会在任务栏看到莫名闪现的标签页而以为中毒了。
 *
 * 另一个必须说清的：点开会话会清掉平台上的未读红点。
 *   消息已经进本地库了，红点留着只会重复提醒。
 */

const CHAT_ALARM = 'watch-chat';
const CHAT_PERIOD_MIN = 10;
// 通知点开后要跳到哪个页面。通知 id 与 URL 的映射只存在内存里，
// service worker 被回收就丢了 —— 所以点通知时如果没有映射，就退回到
// 打开用户配置的第一个聊天页
let chatUrlByNotify = {};

async function scanChatPages(force = false) {
  const conf = await chrome.storage.local.get(['chatUrls', 'chatOn']);
  const urls = (conf.chatUrls || []).map((u) => String(u || '').trim()).filter(Boolean);
  if ((!conf.chatOn && !force) || !urls.length) return { skipped: true };

  let addedHr = 0;
  let unread = 0;
  let conversations = 0;
  const titles = [];
  const samples = [];

  for (const url of urls.slice(0, 3)) {
    let tabId = null;
    try {
      const tab = await chrome.tabs.create({ url, active: false });
      tabId = tab.id;
      await waitForComplete(tabId, 30000);
      // 会话列表与消息体都是异步渲染的，等页面 complete 之后还要再给两秒
      await sleep(2500);
      const res = await chrome.tabs
        .sendMessage(tabId, { type: 'sync-chat-now', deep: true, max: 4 })
        .catch(() => null);
      if (!res || !res.ok) continue;
      addedHr += res.added_hr || 0;
      unread += res.unread || 0;
      conversations += res.conversations || 0;
      for (const item of res.items || []) {
        if (!item.added_hr) continue;
        if (item.title) titles.push(item.title);
        if (item.last_hr) samples.push(`${item.title || '会话'}：${item.last_hr}`);
      }
    } catch {
      // 单个聊天页失败不影响其他平台
    } finally {
      if (tabId !== null) chrome.tabs.remove(tabId).catch(() => {});
    }
  }

  const summary = {
    at: Date.now(),
    addedHr,
    unread,
    conversations,
    titles: titles.slice(0, 5),
    note: addedHr
      ? `HR 新增 ${addedHr} 条消息`
      : unread
        ? `有 ${unread} 个会话未读，但没读到新内容`
        : '没有新消息',
  };
  await chrome.storage.local.set({ chatLast: summary });

  if (addedHr > 0) {
    const id = `chat-${Date.now()}`;
    chatUrlByNotify[id] = urls[0];
    chrome.notifications.create(id, {
      type: 'basic',
      iconUrl: 'icon128.png',
      title: `HR 回了 ${addedHr} 条消息`,
      message: (samples[0] || titles[0] || '有新回复').slice(0, 120),
      priority: 2,
    });
    chrome.action.setBadgeBackgroundColor({ color: '#ff3b30' });
    chrome.action.setBadgeText({ text: String(Math.min(addedHr, 99)) });
  } else if (unread > 0) {
    const id = `chat-unread-${Date.now()}`;
    chatUrlByNotify[id] = urls[0];
    chrome.notifications.create(id, {
      type: 'basic',
      iconUrl: 'icon128.png',
      title: `有 ${unread} 个会话未读`,
      message: '点开看看；如果一直读不到内容，可能是平台改版了会话列表结构',
    });
  }

  return summary;
}

async function scheduleChat(enabled) {
  await chrome.alarms.clear(CHAT_ALARM);
  if (!enabled) {
    chrome.action.setBadgeText({ text: '' });
    return;
  }
  // 2 分钟后跑第一次：刚装完就开标签页会撞上用户正在看的页面
  chrome.alarms.create(CHAT_ALARM, { delayInMinutes: 2, periodInMinutes: CHAT_PERIOD_MIN });
}

chrome.notifications.onClicked.addListener((id) => {
  if (id.startsWith('hr-ask-') || id.startsWith('ap-')) {
    chrome.storage.local.get('baseUrl').then(({ baseUrl }) => chrome.tabs.create({ url: (baseUrl || DEFAULT_BASE) + '/#autopilot', active: true }));
    chrome.notifications.clear(id);
    return;
  }
  const url = chatUrlByNotify[id];
  if (url) chrome.tabs.create({ url, active: true });
  chrome.notifications.clear(id);
  chrome.action.setBadgeText({ text: '' });
});

async function scheduleWatch(enabled) {
  await chrome.alarms.clear(WATCH_ALARM);
  if (!enabled) return;
  // delayInMinutes 给 3 分钟：装完扩展马上跑一次会撞上用户正在浏览的页面
  chrome.alarms.create(WATCH_ALARM, { delayInMinutes: 3, periodInMinutes: WATCH_PERIOD_MIN });
}

chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === WATCH_ALARM) scanWatchPage();
  if (alarm.name === CHAT_ALARM) scanChatPages();
});

chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message) return undefined;
  if (message.type === 'watch-now') {
    scanWatchPage(true).then((r) => sendResponse({ ok: true, result: r }));
    return true;
  }
  if (message.type === 'watch-schedule') {
    scheduleWatch(Boolean(message.enabled)).then(() => sendResponse({ ok: true }));
    return true;
  }
  if (message.type === 'crawl-start') {
    crawlSearch(message.url, message.pages).then((r) => sendResponse({ ok: true, result: r }));
    return true;
  }
  if (message.type === 'crawl-last') {
    chrome.storage.local.get('crawlLast').then((s) => sendResponse({ ok: true, last: s.crawlLast || null }));
    return true;
  }
  if (message.type === 'discover-start') {
    discoverAll(message.url, message.pages, message.maxKeywords || 3)
      .then((r) => sendResponse({ ok: true, result: r }));
    return true;
  }
  if (message.type === 'discover-last') {
    chrome.storage.local.get('discoverLast').then((s) => sendResponse({ ok: true, last: s.discoverLast || null }));
    return true;
  }
  if (message.type === 'chat-now') {
    scanChatPages(true).then((r) => sendResponse({ ok: true, result: r }));
    return true;
  }
  if (message.type === 'chat-schedule') {
    scheduleChat(Boolean(message.enabled)).then(() => sendResponse({ ok: true }));
    return true;
  }
  return undefined;
});

// service worker 每次唤醒都会重新执行，所以要判断是否已经排过，
// 否则每醒一次就多一个 alarm（同名 alarm 会覆盖，但仍然重复创建）
chrome.alarms.get(WATCH_ALARM).then(async (existing) => {
  const conf = await chrome.storage.local.get('watchOn');
  if (conf.watchOn && !existing) {
    chrome.alarms.create(WATCH_ALARM, { delayInMinutes: 3, periodInMinutes: WATCH_PERIOD_MIN });
  }
});

// 聊天监控的闹钟同样要恢复：MV3 的 service worker 会被回收，
// alarm 虽然持久化，但重新装扩展/改配置后靠这段把状态接回来
chrome.alarms.get(CHAT_ALARM).then(async (existing) => {
  const conf = await chrome.storage.local.get('chatOn');
  if (conf.chatOn && !existing) {
    chrome.alarms.create(CHAT_ALARM, { delayInMinutes: 2, periodInMinutes: CHAT_PERIOD_MIN });
  }
});

/* ---------- Autopilot：自动找岗 + 自动打招呼 ----------
 *
 * 用户只看结果（找到了哪些好岗位、HR 有没有回）。一轮做的事：
 *   1. 问后端要计划：搜索词 × 城市（/api/autopilot/plan）
 *   2. 后台标签页逐个搜索、翻页，卡片摘要入库（复用 crawlPagesOnTab）
 *   3. 让后端跑一轮决策（/api/autopilot/cycle）：规则 + LLM 判断，写打招呼队列，
 *      并返回"哪些候选只有摘要"的补全清单
 *   4. 逐个打开补全清单里的详情页，抓完整 JD 重新入库；补完再决策一轮
 *   5. 领打招呼任务，逐个打开详情页点「立即沟通」发话术，回报结果
 *   6. 顺带扫一遍聊天页同步 HR 回复（已有 scanChatPages）
 *
 * 节奏：默认 2 小时一轮（以后端 goal.interval_min 为准）；动作之间随机间隔；
 * 遇到登录墙 / 验证码 / 当日沟通上限立即停止本轮，并在弹窗里写明原因。
 */

const AP_ALARM = 'autopilot-cycle';
const AP_MAX_PAGES = 3; // 后端 plan.pages_per_keyword 优先
const AP_MAX_ENRICH = 12;
const AP_MAX_GREETS_PER_RUN = 8;
const BOSS_CHAT_URL = 'https://www.zhipin.com/web/geek/chat';
let apRunning = false;

function apReport(text, stage, level) {
  backendCall('/api/autopilot/ext/progress', 'POST', { text: String(text).slice(0, 400), stage: stage || null, level: level || 'info' }).catch(() => {});
}

async function apLog(patch) {
  if (patch && patch.stage) apReport(patch.stage, patch.stage);
  const prev = (await chrome.storage.local.get('apLast')).apLast || {};
  await chrome.storage.local.set({ apLast: { ...prev, ...patch, at: Date.now() } });
}

async function apEnsureScript(tabId) {
  // manifest 里已注入；这里兜底一次（标签页是脚本更新前打开的情况）
  try {
    await chrome.scripting.executeScript({ target: { tabId }, files: ['autopilot.js'] });
  } catch { /* 已注入或页面不允许，忽略 */ }
}


/* ---------- 可见的后台窗口（2026-12-16 修 BOSS 翻页） ----------
 * 根因：chrome.tabs.create({active:false}) 开的标签页 document.visibilityState = 'hidden'。
 *   隐藏页不渲染 → BOSS 用 IntersectionObserver 做的无限滚动永远不触发（实测每个词都卡在 15 条），
 *   而且隐藏页的 setTimeout 被强节流（实测 4 秒的定时器 10 秒后还没执行）。
 * 做法：单独开一个不抢焦点的普通窗口，标签页在它自己的窗口里是 active 的，页面就是可见的。
 *   窗口放在屏幕右下角、尺寸正常（太小或最小化同样会被判为 hidden）。
 */
const AP_USE_API = false;
let apWindowId = null;
const apBgTabs = new Set();
async function apVisibleTab(url) {
  try {
    if (apWindowId != null) await chrome.windows.get(apWindowId);
  } catch { apWindowId = null; }
  if (apWindowId == null) {
    const w = await chrome.windows.create({ url, focused: false, type: 'normal', state: 'normal', width: 1280, height: 900, left: 40, top: 40 });
    apWindowId = w.id;
    return w.tabs[0].id;
  }
  const [t] = await chrome.tabs.query({ windowId: apWindowId });
  if (t) { await chrome.tabs.update(t.id, { url, active: true }); return t.id; }
  const tab = await chrome.tabs.create({ windowId: apWindowId, url, active: true });
  return tab.id;
}
async function apCloseAll() {
  for (const id of apBgTabs) await chrome.tabs.remove(id).catch(() => {});
  apBgTabs.clear();
  await apCloseWindow();
}
async function apCloseWindow() {
  if (apWindowId != null) { const id = apWindowId; apWindowId = null; await chrome.windows.remove(id).catch(() => {}); }
}


/** 后台接口搜索一个词：翻到没有更多 / 连续一页全是已入库 / 达到页数上限。失败返回 null 交给 DOM 兜底。 */
async function apApiSearch(tabId, city, cityCode, keyword, maxPages, seen) {
  let added = 0, scanned = 0, pages = 0, note = '';
  for (let page = 1; page <= maxPages; page += 1) {
    const r = await chrome.tabs.sendMessage(tabId, { type: 'ap-api-search', query: keyword, city: cityCode, page }).catch(() => null);
    if (!r || !r.ok) {
      if (/异常|验证|安全/.test((r && r.reason) || '')) return { added, scanned, pages, note: '风控：' + r.reason, risk: true };
      if (page === 1) return null;            // 第一页就失败：接口不可用，回退到滚动方式
      note = `第 ${page} 页接口返回异常（${(r && (r.reason || r.code)) || '无响应'}）`;
      break;
    }
    pages = page;
    let pageNew = 0;
    for (const item of r.items) {
      if (seen.has(item.source_job_id)) continue;
      seen.add(item.source_job_id);
      scanned += 1;
      try {
        const res = await backendCall('/api/jobs/ingest', 'POST', { ...item, detail_level: 'digest' });
        if (res && res.is_new) { added += 1; pageNew += 1; }
      } catch { /* 单条失败跳过 */ }
    }
    if (!r.hasMore) { note = `共 ${page} 页，已到末尾`; break; }
    if (pageNew === 0 && page > 1) { note = `第 ${page} 页全是已入库岗位，提前结束`; break; }
    await sleep(2000 + Math.random() * 2500);
  }
  return { added, scanned, pages, note: note || `翻了 ${pages} 页` };
}

async function apOpen(url, tabId, visible = false) {
  if (tabId == null) {
    if (visible) tabId = await apVisibleTab(url);
    else { const tab = await chrome.tabs.create({ url, active: false }); tabId = tab.id; apBgTabs.add(tabId); }
  } else {
    await chrome.tabs.update(tabId, { url });
  }
  await waitForComplete(tabId, 30000);
  await sleep(1500 + Math.random() * 1500);
  await apEnsureScript(tabId);
  return tabId;
}

async function apEnrich(tabId, items, log) {
  let done = 0;
  for (const it of items.slice(0, AP_MAX_ENRICH)) {
    await apOpen(it.url, tabId);
    const res = await chrome.tabs.sendMessage(tabId, { type: 'ap-scrape-detail' }).catch(() => null);
    if (res && !res.ok && ['login', 'captcha'].includes(res.reason)) {
      log.push(`补全时遇到${res.reason === 'login' ? '登录墙' : '安全验证'}，停止`);
      return { done, stop: res.reason };
    }
    if (res && res.ok) {
      try {
        await backendCall('/api/jobs/ingest', 'POST', {
          source: 'boss', raw_text: res.raw_text, url: res.url,
          source_job_id: res.source_job_id, detail_level: 'full',
        });
        done += 1;
      } catch { /* 单条失败不影响 */ }
    }
    await sleep(2500 + Math.random() * 3500);
  }
  return { done };
}

async function apGreet(tabId, log) {
  let sent = 0;
  let stop = null;
  const remaining = [];
  const claim = await backendCall('/api/autopilot/greets/claim', 'POST', { limit: AP_MAX_GREETS_PER_RUN }).catch(() => null);
  const items = (claim && claim.items) || [];
  for (const it of items) {
    if (stop) {
      // 本轮已停：把领到的任务还回去（不记失败）—— P1-7
      remaining.push(it.id);
      continue;
    }
    await apOpen(it.url, tabId);
    let res = await chrome.tabs.sendMessage(tabId, { type: 'ap-greet', message: it.message, retry: !!it.retry }).catch(() => null);
    if (res && res.ok && res.navigating) {
      // 默认招呼语已发出，页面跳到了聊天页：在那边追加我们的话术
      await waitForComplete(tabId, 30000);
      await sleep(4000 + Math.random() * 2000); // 聊天页会话列表与输入框是异步渲染的（实测 2.5s 不够）
      await apEnsureScript(tabId);
      let s = await chrome.tabs.sendMessage(tabId, { type: 'ap-chat-send', message: it.message }).catch(() => null);
      if (!s || !s.ok) {
        await sleep(4000);
        await apEnsureScript(tabId);
        s = await chrome.tabs.sendMessage(tabId, { type: 'ap-chat-send', message: it.message }).catch(() => null);
      }
      // P1-6：自定义话术没发出去 ≠ 成功。单独返回 partial，由后端记成
      // partial 状态（看板提示 + 允许补发），不能冒充 sent。
      res = s && s.ok ? { ok: true } : { ok: true, partial: true, reason: (s && s.reason) || 'no_response' };
    }
    let status = 'failed';
    let error = null;
    if (res && res.ok) {
      if (res.partial) {
        status = 'partial';
        error = `只发出平台默认招呼语，自定义话术未发出：${res.reason || 'no_response'}`;
      } else {
        status = res.already ? 'skipped' : 'sent';
        error = res.note || null;
        if (status === 'sent') sent += 1;
      }
    } else {
      error = (res && res.reason) || 'no_response';
      if (['login', 'captcha', 'quota'].includes(error)) {
        stop = error;
        remaining.push(it.id);
        log.push({ login: '未登录 BOSS', captcha: '触发安全验证', quota: '今日沟通次数已用完' }[error] + '，停止打招呼');
      }
    }
    if (status !== 'failed' || !['login', 'captcha', 'quota'].includes(error || '')) {
      await backendCall(`/api/autopilot/greets/${it.id}/report`, 'POST', { status, error }).catch(() => {});
    }
    await sleep(8000 + Math.random() * 12000);
  }
  if (remaining.length) {
    await backendCall('/api/autopilot/greets/release', 'POST', { ids: remaining }).catch(() => {});
  }
  return { sent, claimed: items.length, stop, released: remaining.length };
}

async function runAutopilot(trigger = 'alarm') {
  if (apRunning) return { skipped: 'running' };
  apRunning = true;
  const log = [];
  const _push = log.push.bind(log);
  log.push = (...xs) => { xs.forEach((x) => apReport(x, null, /失败|错误|HTTP|没响应/.test(String(x)) ? 'warn' : 'info')); return _push(...xs); };
  let tabId = null;
  apReport(`开始一轮（${trigger}）`, '开始', 'ok');
  const result = { trigger, added: 0, enriched: 0, greeted: 0, queued: 0 };
  try {
    const plan = await backendCall('/api/autopilot/plan', 'GET').catch(() => null);
    if (!plan) { log.push('后端没响应'); return result; }
    if (!plan.enabled) { log.push('Autopilot 已暂停或没有可用简历'); return result; }
    if (plan.interval_min) await scheduleAutopilot(true, plan.interval_min);
    await apLog({ running: true, stage: '搜索岗位', log: [] });

    // 1-2 搜索入库：每个城市一个标签页，在搜索框里换词
    const byCity = {};
    for (const t of plan.search_tasks || []) (byCity[t.city] = byCity[t.city] || []).push(t);
    let cityIdx = 0;
    let riskStop = false;
    if (plan.cooling) log.push(`BOSS 冷却中（到 ${String(plan.cooldown_until || '').slice(11, 16)}），本轮不搜索，只用库存`);
    for (const [city, tasks] of Object.entries(byCity)) {
      if (riskStop) break;
      // 换城市前多等一会儿（2026-12-16：连续秒开三个城市页被 BOSS 返回空页）
      if (cityIdx++ > 0) await sleep(8000 + Math.random() * 7000);
      tabId = await apOpen(tasks[0].url, tabId);
      // 第一页 0 张卡片：等 30 秒重开一次；还是 0 就跳过这个城市
      const probe = await chrome.tabs.sendMessage(tabId, { type: 'page-signature' }).catch(() => null);
      if (!probe || !probe.ok || !probe.count) {
        apReport(`${city} 第一页没有岗位，30 秒后重试`, null, 'warn');
        await sleep(30000);
        tabId = await apOpen(tasks[0].url, tabId);
        const again = await chrome.tabs.sendMessage(tabId, { type: 'page-signature' }).catch(() => null);
        if (!again || !again.ok || !again.count) {
          log.push(`${city} 连续两次空页，可能被风控或需要验证，跳过这个城市`);
          continue;
        }
      }
      const cityCode = (() => { try { return new URL(tasks[0].url).searchParams.get('city') || ''; } catch { return ''; } })();
      const seen = new Set();
      let domMode = false;
      for (let i = 0; i < tasks.length; i += 1) {
        const t = tasks[i];
        // 1) 后台接口：不需要页面可见
        // 2026-12-16 实测：接口连翻几页后 BOSS 返回「您的环境存在异常」（风控），默认关闭接口搜索
        let res = AP_USE_API && !domMode && cityCode
          ? await apApiSearch(tabId, city, cityCode, t.keyword, Math.max(3, plan.pages_per_keyword || 3), seen)
          : null;
        // 2) 接口不可用 → 回退到原来的「可见窗口 + 滚动」方式
        if (!res) {
          if (!domMode) { domMode = true; apReport(`${city} 接口搜索不可用，改用页面滚动`, null, 'warn'); }
          const vt = await apOpen(t.url, null, true);
          res = await crawlPagesOnTab(vt, plan.pages_per_keyword || AP_MAX_PAGES, 'boss');
        }
        result.added += res.added;
        log.push(`${city}「${t.keyword}」新增 ${res.added}/${res.scanned}${res.note ? '（' + res.note + '）' : ''}`);
        // 风控：上报后端进入冷却，整轮停止搜索（阶段 1）
        if (res.risk || /异常|验证|安全|登录/.test(res.note || '')) {
          await backendCall('/api/autopilot/ext/risk', 'POST', { platform: 'boss', note: res.note || '风控' }).catch(() => {});
          riskStop = true;
          break;
        }
        await sleep(3000 + Math.random() * 3000);
      }
    }

    log.push(`搜索阶段共新增 ${result.added} 个岗位`);
    // 3 决策
    await apLog({ stage: '判断岗位' });
    let cyc = await backendCall('/api/autopilot/cycle?trigger=extension', 'POST').catch(() => null);
    if (cyc) result.queued += cyc.queued || 0;

    // 4 补全摘要岗位后再决策一次
    if (cyc && (cyc.enrich || []).length) {
      await apLog({ stage: `补全 ${cyc.enrich.length} 个岗位详情` });
      tabId = tabId ?? (await apOpen('https://www.zhipin.com/', null));
      const en = await apEnrich(tabId, cyc.enrich, log);
      result.enriched = en.done;
      if (en.done) {
        cyc = await backendCall('/api/autopilot/cycle?trigger=extension-enriched', 'POST').catch(() => null);
        if (cyc) result.queued += cyc.queued || 0;
      }
    }

    // 5 打招呼
    if (plan.greet_remaining_today > 0) {
      await apLog({ stage: '打招呼' });
      tabId = tabId ?? (await apOpen('https://www.zhipin.com/', null));
      const g = await apGreet(tabId, log);
      result.greeted = g.sent;
    } else {
      log.push('今日打招呼额度已用完');
    }

    // 5.5 执行你已同意的 HR 请求（发简历 / 回复约面试等）
    const hr = await backendCall('/api/autopilot/hr-actions/claim', 'POST').catch(() => null);
    for (const act of (hr && hr.items) || []) {
      await apLog({ stage: `回复 HR：${act.job_title || ''}` });
      tabId = await apOpen(BOSS_CHAT_URL, tabId);
      await sleep(3000);
      const r = await chrome.tabs.sendMessage(tabId, { type: 'ap-hr-act', title: act.job_title, kind: act.kind, reply: act.reply }).catch(() => null);
      await backendCall(`/api/autopilot/hr-actions/${act.id}/report`, 'POST', { status: r && r.ok ? 'sent' : 'failed', error: r && !r.ok ? r.reason : null }).catch(() => {});
      if (r && r.ok) log.push(`已回复 HR：${act.job_title}`);
      await sleep(5000 + Math.random() * 5000);
    }

    // 6 同步 HR 回复
    await apLog({ stage: '同步 HR 回复' });
    const conf = await chrome.storage.local.get('chatUrls');
    if (!(conf.chatUrls || []).length) await chrome.storage.local.set({ chatUrls: [BOSS_CHAT_URL] });
    const chat = await scanChatPages(true).catch(() => null);
    if (chat && chat.addedHr) log.push(`HR 新回复 ${chat.addedHr} 条`);
    // HR 要简历/电话/面试 → 单独弹一条需要处理的通知
    const dash = await backendCall('/api/autopilot/dashboard?limit=1', 'GET').catch(() => null);
    const waiting = ((dash && dash.hr_actions) || []).filter((a) => a.status === 'review');
    if (waiting.length) {
      chrome.notifications.create(`hr-ask-${Date.now()}`, {
        type: 'basic', iconUrl: 'icon128.png', priority: 2, requireInteraction: true,
        title: `${waiting.length} 个 HR 在等你决定`,
        message: waiting.slice(0, 2).map((a) => `${a.job_title || 'HR'} 要${a.kind_label}`).join('；') + '。点开去同意或忽略',
      });
    }

    if (result.greeted > 0 || result.added > 0) {
      chrome.notifications.create(`ap-${Date.now()}`, {
        type: 'basic', iconUrl: 'icon128.png',
        title: `Autopilot：打了 ${result.greeted} 个招呼`,
        message: `新岗位 ${result.added} 个，补全 ${result.enriched} 个，新入队 ${result.queued} 个。打开工作台「Autopilot」看详情`,
      });
    }
    apReport(`本轮结束：新岗位 ${result.added}，入队 ${result.queued}，打招呼 ${result.greeted}`, '完成', 'ok');
    return result;
  } catch (err) {
    log.push(String(err && err.message ? err.message : err));
    return result;
  } finally {
    await apCloseAll();
    apRunning = false;
    await apLog({ running: false, stage: '完成', result, log });
  }
}

/* 旧的扩展定时器已删除（2026-12-16 阶段 2 接线）
 *
 * 原来扩展自己用 chrome.alarms 的 AP_ALARM 每 period 分钟调 runAutopilot() ——
 * 这是"扩展自己编排"的旧流程。现在编排在后端 agent/runtime.py：
 *   · 定时：后端 tasks/runner.py 的 _maybe_schedule_autopilot 按 interval_min 入队
 *   · 触发动作：后端放 browser_action，扩展心跳（AP_POLL）时领走执行
 * 留着的旧定时器会在用户看不到的时候悄悄跑旧流水线（被后端暂停挡住了暂时不跑，
 * 但一旦开启就会和后端 runtime 叠跑）。删掉。
 *
 * 弹窗的「开启 Autopilot」现在只控制后端 goal.enabled —— 双方各有入口，
 * 状态存在后端，扩展不再自己计时。
 */
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (!message) return undefined;
  if (message.type === 'ap-toggle') {
    // 只记用户意愿；真正的开关由后端 goal 决定（这里顺手调后端设置接口）
    chrome.storage.local.set({ apOn: Boolean(message.enabled) })
      .then(async () => {
        await backendCall('/api/autopilot/goal', 'PUT', { enabled: Boolean(message.enabled) }).catch(() => {});
        return sendResponse({ ok: true });
      });
    return true;
  }
  if (message.type === 'ap-last') {
    chrome.storage.local.get(['apLast', 'apOn']).then((s) => sendResponse({ ok: true, last: s.apLast || null, on: s.apOn !== false }));
    return true;
  }
  return undefined;
});


/* ---------- 远程触发：网页 / agent 点「立即跑一轮」 ----------
 * 网页没法直接调用扩展，所以反过来：扩展每分钟问一次后端，有请求就跑。
 * 顺带上报心跳，网页据此显示"扩展在线 / 正在运行"。
 */
const AP_POLL = 'autopilot-poll';
chrome.alarms.create(AP_POLL, { periodInMinutes: 1 });

/* ---------- 阶段 2：动作执行器 ----------
 * 编排已经搬到后端 agent/runtime.py。扩展这边只做两件事：
 *   1. 心跳时问后端有没有待执行的动作；有就进入连续领取循环
 *   2. 每个动作调用下面已有的原子函数，把结果原样回报
 * 节奏、预算、风控冷却全由后端决定。旧的 runAutopilot 保留为兜底（后端 /agent/mode 返回 legacy 时才用）。
 */
let axBusy = false;
let axTab = null;
async function axTabFor(url, visible) {
  if (axTab != null) { try { await chrome.tabs.get(axTab); } catch { axTab = null; } }
  // visible 标志必须真的生效（2026-12-16 修）
  //
  //   实测：上一轮「补全/打招呼」动作把 axTab 建成了 chrome.tabs.create({active:false})
  //   —— 在用户主窗口里的后台标签，document.visibilityState = 'hidden'。
  //   接着 boss_search 调 axTabFor(url, true)，因为 axTab 非空，apOpen 走的是
  //   chrome.tabs.update(tabId, {url})，**visible 参数被忽略** —— 搜索页仍然在
  //   主窗口的后台标签里打开，永远 hidden，无限滚动不触发，每个词只拿到第一页 15 条。
  //   修法：visible=true 时如果现有 tab 不在可见窗口里，就换用 apVisibleTab 那个窗口的标签。
  if (visible && axTab != null) {
    const info = await chrome.tabs.get(axTab).catch(() => null);
    const inVisibleWindow = apWindowId != null && info && info.windowId === apWindowId;
    if (!inVisibleWindow) axTab = null;   // 丢弃后台标签，下面 apOpen 会新建可见窗口的标签
  }
  axTab = await apOpen(url, axTab, visible);
  return axTab;
}
async function axRun(a) {
  const k = a.kind; const g = a.args || {};
  if (k === 'boss_search') {
    const tab = await axTabFor(g.url, true);
    const probe = await chrome.tabs.sendMessage(tab, { type: 'page-signature' }).catch(() => null);
    if (!probe || !probe.ok || !probe.count) return { ok: false, error: 'empty_first_page', note: '第一页没有岗位（可能风控或需要验证）', pages: 1 };
    const r = await crawlPagesOnTab(tab, g.pages || 3, 'boss');
    const risk = /异常|验证|安全|登录/.test(r.note || '');
    return { ok: !risk, risk, ...r };
  }
  if (k === 'boss_job_detail') {
    const tab = await axTabFor(g.url, false);
    const res = await chrome.tabs.sendMessage(tab, { type: 'ap-scrape-detail' }).catch(() => null);
    if (!res || !res.ok) return { ok: false, error: (res && res.reason) || 'no_response' };
    await backendCall('/api/jobs/ingest', 'POST', { source: 'boss', raw_text: res.raw_text, url: res.url, source_job_id: res.source_job_id, detail_level: 'full' }).catch(() => {});
    return { ok: true };
  }
  if (k === 'boss_greet') {
    const tab = await axTabFor(g.url, false);
    let res = await chrome.tabs.sendMessage(tab, { type: 'ap-greet', message: g.message, retry: !!g.retry }).catch(() => null);
    if (res && res.ok && res.navigating) {
      await waitForComplete(tab, 30000); await sleep(4000 + Math.random() * 2000); await apEnsureScript(tab);
      let s = await chrome.tabs.sendMessage(tab, { type: 'ap-chat-send', message: g.message }).catch(() => null);
      if (!s || !s.ok) { await sleep(4000); await apEnsureScript(tab); s = await chrome.tabs.sendMessage(tab, { type: 'ap-chat-send', message: g.message }).catch(() => null); }
      // P1-6：自定义话术没发出去 → partial，不能冒充 sent
      res = s && s.ok ? { ok: true } : { ok: true, partial: true, reason: (s && s.reason) || 'no_response' };
    }
    if (!res) return { ok: false, error: 'no_response' };
    if (!res.ok) return { ok: false, error: res.reason || 'failed' };
    if (res.partial) return { ok: true, partial: true, reason: res.reason || 'no_response', already: !!res.already };
    return { ok: true, already: !!res.already, note: res.note || null };
  }
  if (k === 'boss_reply_hr') {
    const tab = await axTabFor(BOSS_CHAT_URL, false);
    await sleep(3000);
    const r = await chrome.tabs.sendMessage(tab, { type: 'ap-hr-act', title: g.title, kind: g.kind, reply: g.reply }).catch(() => null);
    return r && r.ok ? { ok: true } : { ok: false, error: (r && r.reason) || 'no_response' };
  }
  if (k === 'boss_sync_chats') {
    const conf = await chrome.storage.local.get('chatUrls');
    if (!(conf.chatUrls || []).length) await chrome.storage.local.set({ chatUrls: [BOSS_CHAT_URL] });
    const r = await scanChatPages(true).catch((e) => ({ error: String(e) }));
    return { ok: !(r && r.error), addedHr: (r && r.addedHr) || 0 };
  }
  if (k === 'close_tabs') {
    axTab = null;
    await apCloseAll();
    return { ok: true };
  }
  return { ok: false, error: 'unknown_kind' };
}
async function axLoop() {
  if (axBusy || apRunning) return;
  axBusy = true;
  let idle = 0;
  try {
    while (idle < 10) {                 // 连续 ~20 秒没有新动作就退出，等下次心跳
      const r = await backendCall('/api/agent/actions/claim', 'POST').catch(() => null);
      const a = r && r.action;
      if (!a) { idle += 1; await sleep(2000); continue; }
      idle = 0;
      let out;
      try { out = await axRun(a); } catch (e) { out = { ok: false, error: String(e && e.message ? e.message : e) }; }
      await backendCall(`/api/agent/actions/${a.id}/result`, 'POST', { ok: !!out.ok, result: out }).catch(() => {});
    }
  } finally { axBusy = false; }
}

async function apPoll() {
  try {
    const ver = chrome.runtime.getManifest ? chrome.runtime.getManifest().version : '';
    const r = await backendCall(`/api/autopilot/ext/poll?running=${apRunning || axBusy}&version=${encodeURIComponent(ver || '')}`, 'GET');
    if (r && r.actions) axLoop();                       // 阶段 2：后端编排，扩展执行
    else if (r && r.run && r.legacy && !apRunning) runAutopilot('web');   // 兜底：旧流程
  } catch { /* 后端没开就下次再问 */ }
}
chrome.alarms.onAlarm.addListener((alarm) => { if (alarm.name === AP_POLL) apPoll(); });
apPoll();
