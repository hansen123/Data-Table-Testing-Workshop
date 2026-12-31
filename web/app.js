/* 数据表处理测试工坊 — 前端逻辑
   无构建步骤、无框架依赖：内网离线环境拷贝即用。 */

const S = {
  meta: null, projects: [], cur: null, ddlTimer: null,
  // 平台测试状态筛选：projects 恒为全量（去重/查找用），projectsView 是筛选后渲染用
  projFilter: '', projectsView: [],
  audit: null, covOpen: false, editingSource: false, reqExpanded: false,
  // 全局后台任务快照：左侧任务卡片的实时状态/进度从这里取
  tasks: [],
  // 平台任务清单缓存：null=未查询（只显示本地项目），[]=查过但空
  platformTasks: null,
  // 导入 + 生成是一整条长流程：顶栏按钮要在这期间保持禁用，
  // 避免用户以为没反应又点一次，叠出两个项目或两轮生成
  running: false,
  // 用例页筛选条件。切项目时重置，同一项目的刷新（编辑后重载）保留
  caseFilter: { q: '', fp: '', dim: '' },
};

/* ---------------------------------------------------------------- 基础工具 */
const $ = (id) => document.getElementById(id);
const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) =>
  ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));

/* 通用确认框，返回 Promise<boolean>。
   为什么不用原生 confirm()：它在预览面板和嵌入式 webview 里会阻塞渲染进程的输入事件，
   表现为"点了删除按钮没反应"，而且样式无法控制、信息量也放不下。
   参数：title 标题、text 正文（支持换行）、okText/cancelText 按钮文案、danger 红色确认按钮。 */
function askConfirm(opts = {}) {
  const {
    title = '确认', text = '', okText = '确定',
    cancelText = '再想想', danger = false,
  } = opts;

  return new Promise((resolve) => {
    const mask = $('cfModal');
    const prevFocus = document.activeElement;
    $('cfTitle').textContent = title;
    $('cfText').textContent = text;
    $('cfOk').textContent = okText;
    $('cfCancel').textContent = cancelText;
    $('cfOk').className = 'btn ' + (danger ? 'btn-danger' : 'btn-primary');
    mask.classList.add('show');

    let settled = false;
    const finish = (val) => {
      if (settled) return;
      settled = true;
      mask.classList.remove('show');
      document.removeEventListener('keydown', onKey);
      $('cfOk').onclick = null;
      $('cfCancel').onclick = null;
      $('cfX').onclick = null;
      mask.onclick = null;
      if (prevFocus && prevFocus.focus) prevFocus.focus();
      resolve(val);
    };
    /* Enter = 确认、Esc = 取消。默认聚焦"取消"，
       手一抖敲回车不会把数据删掉 —— 删除类操作只有显式点按钮才生效。 */
    const onKey = (e) => {
      if (e.key === 'Escape') { e.preventDefault(); finish(null); }
      else if (e.key === 'Enter' && document.activeElement === $('cfOk')) {
        e.preventDefault(); finish(true);
      }
    };

    // 关闭（× / 点遮罩 / Esc）返回 null，和"点了取消按钮"（false）区分开。
    // 绝大多数场景两者等效（都是"不继续"），但像"预填版 / 空白版"这种
    // 取消按钮本身是有含义的选择时，点 × 应该是"什么都不做"，不能当成选了空白版。
    $('cfOk').onclick = () => finish(true);
    $('cfCancel').onclick = () => finish(false);
    $('cfX').onclick = () => finish(null);
    mask.onclick = (e) => { if (e.target === mask) finish(null); };
    document.addEventListener('keydown', onKey);
    $('cfCancel').focus();
  });
}

/* 通用编辑框，替代原生 prompt()。
   prompt 在预览面板里会阻塞渲染进程，而且 SQL 要改 4 段，连着弹 4 个框没法整体校对。 */
function openEditModal({ title, fields, onSave }) {
  const mask = $('editModal');
  $('editTitle').textContent = title;
  $('editBody').innerHTML = fields.map((f, i) => `
    <label class="fld">
      <span>${esc(f.label)}${f.hint ? ` <span class="hint">— ${esc(f.hint)}</span>` : ''}</span>
      ${f.multiline
        ? `<textarea rows="${f.rows || 5}" data-i="${i}"
             style="min-height:0">${esc(f.value || '')}</textarea>`
        : `<input type="text" data-i="${i}" value="${esc(f.value || '')}">`}
    </label>`).join('');
  mask.classList.add('show');

  const done = (ok) => {
    mask.classList.remove('show');
    document.removeEventListener('keydown', onKey);
    $('editSave').onclick = null;
    $('editCancel').onclick = null;
    $('editX').onclick = null;
    mask.onclick = null;
    if (!ok) return;
    const out = {};
    mask.querySelectorAll('[data-i]').forEach((el) => {
      out[fields[+el.dataset.i].key] = el.value;
    });
    onSave(out);
  };
  const onKey = (e) => {
    if (e.key === 'Escape') { e.preventDefault(); tryDismiss(); }
  };
  // 遮罩/ESC 这类"顺手关闭"不能默默丢掉已改的 SQL：有改动先确认。
  // 取消按钮是明确的放弃意图，不拦。
  const initial = fields.map((f) => f.value || '');
  const isDirty = () => Array.from(mask.querySelectorAll('[data-i]'))
    .some((el) => el.value !== initial[+el.dataset.i]);
  const tryDismiss = async () => {
    if (isDirty()) {
      const ok = await askConfirm({
        title: '有未保存的修改',
        text: '编辑框里改过的内容还没保存，关闭会丢弃这些修改。',
        okText: '丢弃并关闭',
        danger: true,
      });
      if (!ok) return;
    }
    done(false);
  };
  $('editSave').onclick = () => done(true);
  $('editCancel').onclick = () => done(false);
  $('editX').onclick = () => done(false);
  mask.onclick = (e) => { if (e.target === mask) tryDismiss(); };
  document.addEventListener('keydown', onKey);
  const first = mask.querySelector('input, textarea');
  if (first) first.focus();
}

function toast(msg, kind = '') {
  const wrap = $('toastWrap');
  // 长消息（模型报错动辄上百字）4 秒根本读不完；按长度和严重度延长，点击可立即关掉
  const life = Math.min(12000, (kind === 'err' ? 6000 : 3600) + msg.length * 60);
  while (wrap.children.length >= 6) wrap.firstChild.remove();
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = msg;
  el.title = '点击关闭';
  const dismiss = () => { el.style.opacity = '0'; el.style.transition = 'opacity .3s'; setTimeout(() => el.remove(), 300); };
  el.onclick = dismiss;
  wrap.appendChild(el);
  setTimeout(dismiss, life);
}

async function api(path, opts = {}) {
  let r;
  const { headers: extraHeaders, ...rest } = opts;
  try {
    r = await fetch('/api' + path, {
      ...rest,
      headers: { 'Content-Type': 'application/json', ...(extraHeaders || {}) },
    });
  } catch (e) {
    // fetch 网络层失败（Safari 报 "Load failed"）：多为服务重启/连接被掐断，
    // 不是业务错误。已完成的步骤已落库，重试即可。
    throw new Error('连接中断：本地服务可能正在重启或已停止。已完成的步骤已保存，请稍后重新点击生成。');
  }
  let body = null;
  try { body = await r.json(); } catch (e) { body = null; }
  if (!r.ok) {
    const msg = (body && (body.message || body.detail)) || `请求失败（HTTP ${r.status}）`;
    throw new Error(typeof msg === 'string' ? msg : JSON.stringify(msg));
  }
  return body;
}

function busy(btn, on, text = '处理中') {
  if (!btn) return;
  if (on) {
    btn.dataset.old = btn.innerHTML;
    btn.disabled = true;
    btn.innerHTML = `<span class="busy"><span class="spin"></span>${esc(text)}…</span>`;
  } else {
    btn.disabled = false;
    if (btn.dataset.old) btn.innerHTML = btn.dataset.old;
  }
}

function hasParsedQueue() {
  return ingestQueue.some((x) => x.data);
}

/* 顶栏按钮跟随当前状态，而不是永远摆一个灰按钮：
   有项目 = 整体重跑；没项目但上传文件已解析 = 建项目并生成；
   两样都没有 = 先隐藏，避免让人以为主功能坏了。 */
function syncTopPipe() {
  const btn = $('btnPipe');
  if (!btn) return;
  const hasProject = !!S.cur;
  const hasQueue = hasParsedQueue();

  if (S.running) {
    btn.hidden = false;
    btn.disabled = true;
    btn.textContent = '导入中…';
    btn.title = '正在解析文档并建项目，生成会转入后台任务';
    return;
  }
  if (hasProject) {
    btn.hidden = false;
    btn.disabled = !!S.saving || !!liveTaskFor(S.cur.id);
    btn.textContent = hasUnsaved() ? '保存并重新生成' : S.cur.stats.points ? '重新生成全部' : '一键生成';
    btn.title = hasUnsaved() ? '先保存表单，再生成全部产出' : '使用已保存的来源生成全部产出';
    return;
  }
  if (hasQueue) {
    btn.hidden = false;
    btn.disabled = false;
    btn.textContent = '导入并生成';
    btn.title = '用已解析的上传文件建项目，并直接生成功能点、用例和 SQL';
    return;
  }
  btn.hidden = true;
  btn.disabled = true;
  btn.textContent = '一键生成';
  btn.title = '请先在左侧选择项目，或上传需求文档';
}

const pct = (a, b) => (b ? Math.round((a / b) * 100) : 0);

/* ---------------------------------------------------------------- 初始化 */
async function boot() {
  try {
    S.meta = await api('/meta');
    $('dialectCount').textContent = `方言：${S.meta.dialects.length} 种`;
    if (S.meta.llm && S.meta.llm.key_plaintext) {
      renderWarnings(['未安装 cryptography：密钥/密码无法保存（已拒绝明文落库）。执行 pip install cryptography 并重启服务后恢复。'], '安全提示');
    }
    // 构建号：用来确认"页面跑的是不是最新代码"。排查缓存问题时一眼就能看出
    if ($('buildStamp')) $('buildStamp').textContent = `前端构建 ${S.meta.web_build || '未知'}`;
    const dbSel = $('dbType');
    if (dbSel) {
      dbSel.innerHTML = S.meta.dialects
        .filter((d) => ['oracle', 'mysql', 'postgresql', 'dm', 'hive'].includes(d.code))
        .map((d) => `<option value="${esc(d.code)}">${esc(d.label)}</option>`).join('');
    }
    await refreshPlatform();
    await refreshStdDictSummary();
    await loadProjects();
    // 全局轮询后台任务：主流程都转后台了，任何页面上都要能看到任务完成提示
    refreshTasks();
    setInterval(refreshTasks, 2500);
    document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshTasks(); });
  } catch (e) {
    toast(e.message, 'err');
  }
}

async function refreshProjectCards() {
  S.projects = await api('/projects');
  await refreshStatusOptions();
  await refreshProjectView();
  renderProjectList();
  if (S.cur && !$('inputSummary').hidden) renderNextStep(S.cur);
}

async function loadProjects(selectId) {
  await refreshProjectCards();
  const view = S.projectsView;
  const target = selectId ?? (S.cur ? S.cur.id : (view[0] && view[0].id));
  if (target) await openProject(target);
  else renderEmpty();
}

/* 平台测试状态筛选：选项从数据聚合（后端 status-options），不硬编码枚举。
   选中的状态消失时（如项目全被归档）自动回落到「全部」。 */
async function refreshStatusOptions() {
  try {
    const o = await api('/projects/status-options');
    const opts = [['', '全部']];
    (o.statuses || []).forEach((s) => opts.push([s, s]));
    if (o.has_unset) opts.push(['__unset__', '未记录']);
    if (o.has_manual) opts.push(['__manual__', '手工']);
    const sel = $('projStatusFilter');
    sel.innerHTML = opts.map(([v, l]) =>
      `<option value="${esc(v)}">${esc(l)}</option>`).join('');
    sel.value = S.projFilter;
    if (sel.value !== S.projFilter) S.projFilter = '';
  } catch (e) { /* 选项拉取失败不阻断列表 */ }
}

async function refreshProjectView() {
  S.projectsView = S.projFilter
    ? await api('/projects?status=' + encodeURIComponent(S.projFilter))
    : S.projects;
  // 「显示/总数」计数移到 renderProjectList：那里才知道待拉取任务卡筛掉多少，
  // 两处各算一份必然对不上口径
}

async function onProjFilterChange() {
  S.projFilter = $('projStatusFilter').value;
  try {
    await refreshProjectView();
    renderProjectList();
  } catch (e) { toast(e.message, 'err'); }
}

/* 左侧 = 任务列表：一个分析任务一张卡片，卡片上直接带最新任务的
   状态、进度和取消入口，并发执行时不用离开当前页面。 */
/* 旧版本把"项目忙被锁拒绝"的重复点击也记成 failed 任务，ID 比真正在跑/已完成
   的任务新；这里优先展示在飞任务，并不拿这类记录当项目状态。 */
const BUSY_REJECT_MSG = '该项目正在生成/执行中，请等当前操作完成后再操作';

function isBusyRejectTask(t) {
  return !!(t && t.status === 'failed' && (t.message || '').trim() === BUSY_REJECT_MSG);
}

function liveTaskFor(pid) {
  return S.tasks.find((t) => t.project_id === pid
    && ['queued', 'running'].includes(t.status)) || null;
}

function latestTaskFor(pid) {
  const mine = S.tasks.filter((t) => t.project_id === pid);
  return liveTaskFor(pid) || mine.find((t) => !isBusyRejectTask(t)) || mine[0] || null;
}

function liveBusyTip(t) {
  const label = TASK_KIND[t.kind] || t.kind;
  return `该项目正在${t.status === 'queued' ? '排队' : '执行'}中（${label} ${t.progress || 0}%），请等当前任务完成后再操作`;
}

/* 连库执行类任务完成后，项目卡 meta 行已经有「27/30 通过」红绿徽标；
   状态行再挂一个「完成」只是同一件事说两遍，还把卡片撑高一行。
   这类重复状态行收敛为只留通过结果徽标，其余任务（生成/失败/取消）照常显示。 */
const EXEC_KINDS = ['execute', 'async-execute'];

function runCoversTask(t, lr) {
  return !!(lr && lr.status === 'done' && t && t.status === 'done'
    && EXEC_KINDS.includes(t.kind));
}

/* 生成类任务在飞时，产出随时会被整批覆盖：编辑/删除入口要锁住，
   否则用户改的是马上要被冲掉的旧版本，还以为改生效了。 */
const GEN_KINDS = ['async-all', 'async-points', 'async-cases', 'async-sql',
                   'pipeline', 'points', 'cases', 'sql'];

function genRunningFor(pid) {
  return S.tasks.find((t) => t.project_id === pid
    && ['queued', 'running'].includes(t.status) && GEN_KINDS.includes(t.kind)) || null;
}

function guardGen() {
  if (S.cur && genRunningFor(S.cur.id)) {
    toast('该项目正在重新生成，完成后才能编辑/删除产出', 'err');
    return true;
  }
  return false;
}

function syncGenBar() {
  const bar = $('genBar');
  const t = S.cur && genRunningFor(S.cur.id);
  if (!t) { bar.hidden = true; return; }
  bar.textContent = `正在重新生成（${TASK_KIND[t.kind] || t.kind} ${t.progress || 0}%）：`
    + '当前展示的是上一版产出，编辑/删除已暂时锁定，完成后自动刷新。';
  bar.hidden = false;
}

function taskLineHTML(t) {
  if (!t) return '<span class="tag gray">未运行</span>';
  const [label, cls] = TASK_STATUS[t.status] || [t.status, 'gray'];
  const kind = TASK_KIND[t.kind] || t.kind;
  const prog = Math.max(0, Math.min(100, t.progress || 0));
  const tip = esc(t.message || '');
  if (['queued', 'running'].includes(t.status)) {
    return `<span class="tag ${cls}" title="${tip}">${esc(label)}</span>
      <span class="tl-kind">${esc(kind)}</span>
      <span class="tl-bar"><span style="width:${prog}%"></span></span>
      <span class="tl-pct">${prog}%</span>
      <button class="tl-cancel" title="取消这个任务"
        onclick="event.stopPropagation();cancelTask(${t.id})">取消</button>`;
  }
  // 失败/中断不能只靠悬停 title：原因常驻展示（点击展开全文），并给重试入口
  const bad = ['failed', 'interrupted'].includes(t.status);
  return `<span class="tag ${cls}" title="${tip}">${esc(label)}</span>
    <span class="tl-kind">${esc(kind)}</span>
    ${bad ? `<button class="tl-retry" title="重新发起这个任务"
      onclick="event.stopPropagation();retryTask(${t.id})">重试</button>` : ''}
    ${bad && t.message ? `<div class="tl-msg" title="点击展开/收起全文"
      onclick="event.stopPropagation();this.classList.toggle('open')">${esc(t.message)}</div>` : ''}`;
}

/* 平台任务命名约定「层级_需求名_任务名」：只切前两刀，任务名里再带下划线不影响。
   不合规的名字返回 null，归组时兜底，不硬拆。 */
function parseReqName(name) {
  const s = String(name || '');
  const i = s.indexOf('_');
  if (i <= 0) return null;
  const j = s.indexOf('_', i + 1);
  if (j <= i + 1 || j === s.length - 1) return null;
  return { group: s.slice(0, j), task: s.slice(j + 1) };
}

/* 平台待拉取任务（全量）：已有本地项目的由项目卡代表，不重复出卡。
   order 保留平台返回顺序，供组内排序用。 */
function pendingPlatformTasks() {
  const localTids = new Set(S.projects.map((p) => p.source_task_id).filter(Boolean));
  return (S.platformTasks || [])
    .map((t, order) => ({ t, order }))
    .filter(({ t }) => !localTids.has(t.TASK_ID) && !(t.existing || []).length);
}

/* 平台测试状态筛选口径与后端 /projects?status= 对齐（source_status 原样精确匹配）：
   ''=全部；'__manual__'=手工项目专属，平台任务一律不匹配；
   '__unset__'=有来源但状态没记录；其余按状态原文匹配。 */
function taskStatusMatches(t, pf) {
  if (!pf) return true;
  if (pf === '__manual__') return false;
  const st = t.STATUS || '';
  return pf === '__unset__' ? !st : st === pf;
}

/* 统一清单：需求分组（平台任务 + 本地项目合并）+ 手工项目组。
   任务卡 = 项目卡：未拉取的平台任务点一下建项目，已建的点开最新。 */
function renderProjectList() {
  const box = $('projectList');
  const groups = new Map();   // group -> {cards: [], order}
  const put = (g, card) => {
    if (!groups.has(g)) groups.set(g, { cards: [], order: groups.size });
    groups.get(g).cards.push(card);
  };

  // 平台任务：只补「还没有本地项目」的，已有项目的由项目卡代表。
  // 平台测试状态筛选同样作用于待拉取卡，否则筛某个状态时上方仍挂着全部
  // 未拉取任务，清单和计数都对不上。
  const pendAll = pendingPlatformTasks();
  const pendView = S.projFilter
    ? pendAll.filter(({ t }) => taskStatusMatches(t, S.projFilter))
    : pendAll;
  pendView.forEach(({ t, order }) => {
    const parsed = parseReqName(t.TASK_NAME);
    put(parsed ? parsed.group : '未分组', { kind: 'task', t, order });
  });

  // 本地项目：有来源任务的按命名归组，手工项目单独一组。
  // 渲染用筛选后的视图；去重（localTids）仍用全量，避免被筛掉的项目
  // 对应的平台任务卡误显示成「未拉取」。
  const projects = S.projectsView || S.projects;
  projects.forEach((p) => {
    const parsed = p.source_task_id ? parseReqName(p.name) : null;
    put(p.source_task_id ? (parsed ? parsed.group : '未分组') : '手工项目',
        { kind: 'project', p });
  });

  // 计数与清单同源：项目卡 + 待拉取任务卡一起算「显示/总数」
  $('projFilterCount').textContent = S.projFilter
    ? `${projects.length + pendView.length}/${S.projects.length + pendAll.length}`
    : '';

  if (!groups.size) {
    box.innerHTML = `<div class="empty" style="padding:18px 8px; font-size:12px">${
      S.projFilter ? '没有符合当前平台测试状态筛选的任务或项目' : '还没有项目，点左侧导航「平台任务」开始'
    }</div>`;
    return;
  }

  // 组内：未拉取任务卡在前（保持平台顺序），项目卡按卡片时间 updated_at 倒序
  for (const { cards } of groups.values()) {
    cards.sort((a, b) => {
      if (a.kind !== b.kind) return a.kind === 'task' ? -1 : 1;
      if (a.kind === 'task') return a.order - b.order;
      return (b.p.updated_at || '').localeCompare(a.p.updated_at || '');
    });
  }

  // 组间：按组内最近项目时间倒序；纯任务组（无项目、无时间）排在其后；
  // 手工项目永远垫底（沿用原约定）
  const latestTime = (g) => g.cards.reduce((m, c) =>
    c.kind === 'project' && (c.p.updated_at || '') > m ? (c.p.updated_at || '') : m, '');
  const ordered = [...groups.entries()].sort((a, b) => {
    if (a[0] === '手工项目') return 1;
    if (b[0] === '手工项目') return -1;
    const la = latestTime(a[1]), lb = latestTime(b[1]);
    if (la && lb) return lb.localeCompare(la);
    if (la) return -1;
    if (lb) return 1;
    const ao = Math.min(...a[1].cards.map((c) => c.kind === 'task' ? c.order : 1000));
    const bo = Math.min(...b[1].cards.map((c) => c.kind === 'task' ? c.order : 1000));
    return ao - bo;
  });

  box.innerHTML = ordered.map(([g, { cards }]) => {
    const total = cards.length;
    const tested = cards.filter((c) => c.kind === 'project' && c.p.has_done_run).length;
    const prog = total ? `${tested}/${total} 已测` : '';
    return `<div class="req-group">
      <div class="req-hd"><b>${esc(g)}</b><span class="req-prog">${prog}</span></div>
      ${cards.map((c) => c.kind === 'task' ? taskCardHTML(c.t) : projCardHTML(c.p)).join('')}
    </div>`;
  }).join('');

  box.querySelectorAll('.proj-item[data-id]').forEach((el) => {
    el.onclick = (e) => {
      if (e.target.closest('.proj-del') || e.target.closest('.tl-cancel')) return;
      openProject(+el.dataset.id);
    };
    el.onkeydown = (e) => {
      if ((e.key === 'Enter' || e.key === ' ') && e.target === el) {
        e.preventDefault();
        openProject(+el.dataset.id);
      }
    };
  });
  box.querySelectorAll('.proj-del').forEach((btn) => {
    btn.onclick = (e) => {
      e.stopPropagation();
      deleteProject(+btn.dataset.del);
    };
  });
  box.querySelectorAll('.proj-item[data-pull]').forEach((el) => {
    // div 的 disabled 不拦点击，busy 期间手动挡重入
    const go = () => { if (!el.disabled) pullTask(el.dataset.pull, el); };
    el.onclick = go;
    el.onkeydown = (e) => {
      if ((e.key === 'Enter' || e.key === ' ') && e.target === el) { e.preventDefault(); go(); }
    };
  });
}

function projCardHTML(p) {
  const dl = (S.meta?.dialects || []).find((d) => d.code === p.dialect);
  const t = latestTaskFor(p.id);
  const live = t && ['queued', 'running'].includes(t.status);
  const parsed = p.source_task_id ? parseReqName(p.name) : null;
  const lr = p.last_run;
  const runTag = lr && lr.status === 'done'
    ? `<span class="tag ${runVerdict(lr).cls}" title="最近一次执行 R${String(lr.id).padStart(6, '0')} · ${runVerdict(lr).label}">${lr.is_demo ? '演示 ' : ''}${lr.passed}/${lr.total} ${runVerdict(lr).cls === 'pass' ? '通过' : runVerdict(lr).label}</span>`
    : '';
  // meta 要单行省略（窄屏三列尤其需要）：文字必须进 .meta-txt 才有 ellipsis，
  // 执行结果 tag 不参与压缩；完整内容放 title，截断了也读得到
  const metaTxt = `${dl ? dl.label : p.dialect} · ${p.point_count || 0} 点 / ${p.case_count || 0} 例 · ${(p.updated_at || '').slice(5, 16)}`;
  const srcTxt = `${p.developer ? '研发 ' + p.developer : ''}${p.developer && p.source_task_id ? ' · ' : ''}${p.source_task_id || ''}`;
  const dup = runCoversTask(t, lr);
  return `
  <div class="proj-item ${S.cur && S.cur.id === p.id ? 'active' : ''} ${live ? 'live' : ''}"
       data-id="${p.id}" tabindex="0" role="button" aria-label="打开项目 ${esc(p.name)}">
    <button type="button" class="proj-del" data-del="${p.id}" title="归档这个项目" aria-label="归档项目 ${esc(p.name)}">×</button>
    <div class="nm">${esc(parsed ? parsed.task : p.name)}</div>
    <div class="meta" title="${esc(metaTxt)}">${p.is_rehearsal ? '<span class="tag warn">演练</span>' : ''}<span class="meta-txt">${esc(metaTxt)}</span>${runTag}</div>
    ${srcTxt ? `<div class="meta src" title="${esc(srcTxt)}"><span class="meta-txt">${esc(srcTxt)}</span></div>` : ''}
    <div class="task-line" data-tl="${p.id}"${dup ? ' hidden' : ''}>${dup ? '' : taskLineHTML(t)}</div>
  </div>`;
}

function taskCardHTML(t) {
  const parsed = parseReqName(t.TASK_NAME);
  const metaTxt = `${t.TASK_ID} · ${t.DEVELOPER || '未注明研发'}${t.STATUS ? ' · ' + t.STATUS : ''}`;
  return `
  <div class="proj-item pending" data-pull="${esc(t.TASK_ID)}" tabindex="0" role="button"
       aria-label="拉取任务 ${esc(t.TASK_ID)} ${esc(t.TASK_NAME)} 建项目"
       title="点击建项目：需求 / 口径 / 表结构 / 研发人员自动带入">
    <div class="nm">${esc(parsed ? parsed.task : t.TASK_NAME)} <span class="tag gray">未拉取</span></div>
    <div class="meta" title="${esc(metaTxt)}"><span class="meta-txt"><span class="mono">${esc(t.TASK_ID)}</span> · ${esc(t.DEVELOPER || '未注明研发')}${t.STATUS ? ' · ' + esc(t.STATUS) : ''}</span></div>
  </div>`;
}

/* 轮询只更新卡片里的状态行，不整列表重绘：
   避免 2.5 秒一次的重绘打断 hover/点击。 */
function syncSidebarTasks() {
  document.querySelectorAll('#projectList .proj-item').forEach((el) => {
    const pid = +el.dataset.id;
    const t = latestTaskFor(pid);
    const line = el.querySelector('[data-tl]');
    if (!line) return;
    const live = !!(t && ['queued', 'running'].includes(t.status));
    el.classList.toggle('live', live);
    // 执行完成且 meta 已有通过徽标 → 隐藏状态行；新任务开始或结果变了再显示
    const proj = S.projects.find((x) => x.id === pid);
    const dup = runCoversTask(t, proj && proj.last_run);
    if (dup) {
      if (!line.hidden) { line.hidden = true; line.innerHTML = ''; }
      return;
    }
    if (line.hidden) {
      line.hidden = false;
      line.innerHTML = taskLineHTML(t);
      return;
    }
    // 结构变化（取消按钮出现/消失）才重建 DOM；其余原地改文本和进度。
    // 每轮 innerHTML 重建会让鼠标正按着的节点失效，点击落空、hover 闪烁
    if (live !== !!line.querySelector('.tl-cancel')) {
      line.innerHTML = taskLineHTML(t);
      return;
    }
    const [label, cls] = t ? (TASK_STATUS[t.status] || [t.status, 'gray']) : ['未运行', 'gray'];
    const tag = line.querySelector('.tag');
    if (tag) {
      tag.textContent = label;
      tag.className = 'tag ' + cls;
      tag.title = t ? (t.message || '') : '';
    }
    const kind = line.querySelector('.tl-kind');
    if (kind) kind.textContent = t ? (TASK_KIND[t.kind] || t.kind) : '';
    if (live) {
      const prog = Math.max(0, Math.min(100, t.progress || 0));
      const bar = line.querySelector('.tl-bar > span');
      if (bar) bar.style.width = prog + '%';
      const pctEl = line.querySelector('.tl-pct');
      if (pctEl) pctEl.textContent = prog + '%';
    }
  });
  syncGenBar();
}

/* 删除一个分析项目。确认框里写清连带删掉多少内容 ——
   只说"确定删除吗"的话，用户不知道背后有多少功能点和用例一起没了。 */
async function deleteProject(id) {
  const p = S.projects.find((x) => x.id === id);
  const nm = p ? p.name : `项目 #${id}`;
  const detail = p
    ? `它的 ${p.point_count} 个功能点、${p.case_count} 条用例和对应 SQL 会从列表移入归档。`
    : '它的功能点、用例和 SQL 会从列表移入归档。';
  const ok = await askConfirm({
    title: '归档项目',
    text: `「${nm}」\n\n${detail}\n\n执行记录与报告会保留，可在库中追溯。`,
    okText: '归档',
    danger: true,
  });
  if (!ok) return;

  try {
    await api(`/projects/${id}`, { method: 'DELETE' });
    if (S.cur && S.cur.id === id) S.cur = null;
    await loadProjects();
    toast(`已归档「${nm}」`, 'ok');
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* 没有打开项目时，模型按钮显示**模型库里的默认模型**。
   模型是全局配置，不该因为"还没选项目"就显示未配置 —— 那会让人以为要重新配一遍。
   模型库里没有默认项时才显示未配置。 */
async function showDefaultModelChip() {
  let d = null;
  try {
    if (!modelCache.length) modelCache = await api('/models');
    d = modelCache.find((m) => m.is_default) || null;
  } catch (e) { /* 拿不到就按未配置显示，不影响其他功能 */ }

  const el = $('navLlmState');
  const warn = !d || d.mode === 'mock';
  if (el) {
    el.textContent = d ? d.name : '未配置';
    el.classList.toggle('warn', warn);
    el.classList.toggle('ok', !warn);
  }
  const item = $('navLlm');
  if (item) {
    item.classList.toggle('warn', warn);
    item.classList.toggle('ok', !warn);
    item.title = d ? `模型配置：${d.name}${d.mode === 'mock' ? '（离线引擎）' : ''}，点击管理` : '模型配置：未配置，点击新增';
  }
}

// 项目边界比单次请求更长。切走后即使再切回来，也不接收旧页面的回包。
let projectEpoch = 0, resultSeq = 0;
function resetWorkspace() {
  ++projectEpoch;
  ++resultSeq;
  $('inDsn').value = '';
  $('inDsn').closest('details').open = false;
  $('backfillFile').value = '';
  $('backfillBody').replaceChildren();
  $('execBody').replaceChildren();
  $('queryOut').replaceChildren();
  $('btnPickBackfill').disabled = false;
  $('execModeOnline').click();
  S.caseFilter = { q: '', fp: '', dim: '' };
  S.sqlFilter = '';
  $('sqlQ').value = '';
  S.scrollPositions = {};
  document.querySelector('.panels').scrollTop = 0;
}

function renderEmpty() {
  S.reqSeq = (S.reqSeq || 0) + 1;
  S.cur = null;
  resetWorkspace();
  renderWarnings([]);
  S.editingSource = false;
  syncGenBar();
  $('pName').textContent = '未选择项目';
  $('pSub').textContent = '从左侧导航「平台任务」取一个任务，或选择已有项目查看产出';
  $('roTopBadge').hidden = true;
  $('srcTopBadge').hidden = true;
  syncTopPipe();
  ['bPoints', 'bCases', 'bSql'].forEach((k) => { $(k).textContent = '0'; });
  ['pointsBody', 'casesBody', 'sqlBody', 'execBody'].forEach((k) => {
    $(k).innerHTML = `<div class="empty"><b>暂无数据</b>请先在「需求与表」页填写并生成</div>`;
  });
  // 执行页的连接状态也要归零：留着上一个项目的"已配置"，
  // 会让人以为新项目继承了连接，一点执行就连错库
  $('dbConnState').textContent = '未配置连接';
  $('dbConnState').className = 'conn-state unset';
  const dbEl = $('navDbState');
  if (dbEl) { dbEl.textContent = '—'; dbEl.classList.remove('warn', 'ok'); }
  const dbItem = $('navDb');
  if (dbItem) { dbItem.classList.remove('warn', 'ok'); dbItem.title = '目标库：点击设置类型与连接'; }
  $('btnRun').disabled = true;
  $('btnRun').title = '请先选择项目并生成 SQL';
  // 无项目时产出页的动作没有对象：禁用并说明原因，不留点了没反应的按钮
  [['btnDel', '请先打开或新建项目后再归档'],
   ['btnRePoints', '请先新建项目并生成功能点'],
   ['btnGenCases', '请先新建项目并生成功能点'],
   ['btnReCases', '请先新建项目并生成用例'],
   ['btnGenSql', '请先新建项目并生成用例'],
   ['btnReSql', '请先新建项目并生成 SQL']].forEach(([k, why]) => {
    const b = $(k);
    if (!b) return;
    b.disabled = true;
    b.title = why;
  });
  // 导出链接没有项目时是死链接（href="#" 点了跳页顶）：摘掉 href 置灰并说明原因
  ['btnDeliver', 'btnExpSql', 'btnExpMd'].forEach((k) => {
    $(k).removeAttribute('href');
    $(k).classList.add('is-disabled');
    $(k).title = '请先选择项目';
  });
  updateDbTarget();
  $('queryOut').innerHTML = '';
  syncQVerify();
  renderInputSummary();
  showDefaultModelChip();
}

/* ---------------------------------------------------------------- 项目 */
function hasUnsaved() {
  const p = S.cur;
  if (p?.stats?.points && !S.editingSource) return false;
  return $('inName').value !== (p?.name || '')
    || $('inReq').value !== (p?.req_text || '')
    || $('inDdl').value !== (p?.ddl_text || '')
    || $('inRules').value !== (p?.rule_notes || '')
    || $('inRehearsal').checked !== !!p?.is_rehearsal;
}

window.addEventListener?.('beforeunload', e => {
  if (!hasUnsaved() && !ingestQueue.length) return;
  e.preventDefault();
  e.returnValue = '';
});

async function openProject(id, discardConfirmed = false) {
  // 编辑中的来源表单不能被"打开别的项目/刷新"静默覆盖
  if (!discardConfirmed && (hasUnsaved() || (id !== S.cur?.id && ingestQueue.length))) {
    const ok = await askConfirm({
      title: '有未保存的修改',
      text: '来源表单里的修改还没保存，继续会丢弃这些修改。',
      okText: '丢弃并继续', danger: true,
    });
    if (!ok) return false;
  }
  const seq = (S.reqSeq || 0) + 1;
  S.reqSeq = seq;
  try {
    const p = await api(`/projects/${id}`);
    // 快速切 A→B 时，A 的慢响应可能后到；代际号不一致就丢弃
    if (seq !== S.reqSeq) return false;
    // 换了项目就清掉上一个项目的筛选条件，避免"打开新项目却只看到几条用例"
    const switched = !S.cur || S.cur.id !== id;
    if (switched) {
      resetWorkspace();
      ingestQueue = [];
      $('ingestResult').replaceChildren();
    }
    S.cur = p;
    setDrawer(false);   // 窄屏选完项目就收起抽屉，把整宽还给工作区
    S.audit = null;   // 换项目清审计缓存；横幅与功能点页共用 loadAudit 按需拉
    if (switched) S.covOpen = false;
    S.editingSource = false;
    S.reqExpanded = false;
    renderWarnings([]);
    renderProjectList();
    renderAll();
    // 规则库/数据字典是全局页：从它点项目卡应落到该项目产出
    if (switched && ($('panel-rules').classList.contains('active')
        || ($('panel-stddict') && $('panel-stddict').classList.contains('active')))) {
      switchTab('input');
    }
    // 执行/查数区是上一个项目的结果，切项目必须清掉再拉本项目的最近一次执行，
    // 否则会把 A 项目的"19/19 通过"当成 B 项目的结论
    if (switched) {
      $('execBody').innerHTML = '<div class="empty"><b>暂无执行结果</b>生成 SQL 后可在「执行」页连库执行或离线回填</div>';
      $('queryOut').innerHTML = '';
      showLatestRun(id);
    }
    return true;
  } catch (e) {
    if (seq === S.reqSeq) toast(e.message, 'err');
    return false;
  }
}

/* 审计是"按需调用"的重接口（要遍历全部 SQL），loadAudit 按项目缓存去重。
   顶部横幅与功能点页共用：renderAll 触发一次拉取，切页复用缓存，生成/编辑后强制刷新。 */
async function loadAudit(force = false) {
  if (!S.cur) return null;
  const id = S.cur.id;
  if (!force && S.audit && S.audit.__pid === id) return S.audit;
  if (S.auditLoading === id) return S.audit;
  S.auditLoading = id;
  try {
    const a = await api(`/projects/${id}/audit`);
    if (S.cur && S.cur.id === id) {
      a.__pid = id;
      S.audit = a;
    }
  } catch (e) {
    if (S.cur && S.cur.id === id) S.audit = null;
  } finally {
    S.auditLoading = null;
  }
  return S.audit;
}

async function toggleReadonly() {
  const p = S.cur;
  if (!p) return;
  const turningOff = p.readonly_mode !== false;
  const ok = await askConfirm({
    title: turningOff ? '关闭只读模式' : '开启只读模式',
    text: turningOff
      ? '关闭后生成的脚本可能包含 INSERT / UPDATE / DELETE，只能对独立测试库执行。\n有真实数据的库不要关闭。'
      : '开启后脚本只允许 SELECT，生成的造数与清理语句会被丢弃。',
    okText: turningOff ? '关闭只读' : '开启只读',
    danger: turningOff,
  });
  if (!ok) return;
  try {
    await api(`/projects/${p.id}`, {
      method: 'PATCH',
      body: JSON.stringify({ readonly_mode: !turningOff }),
    });
    await openProject(p.id);
    toast(turningOff ? '已关闭只读模式，请重新生成 SQL' : '已开启只读模式', 'ok');
  } catch (e) { toast(e.message, 'err'); }
}

function renderAll() {
  const p = S.cur;
  if (!p) return renderEmpty();
  syncGenBar();
  $('pName').textContent = p.name;
  $('pName').title = p.name;
  const srcBits = [];
  if (p.source_task_id) srcBits.push(`来源任务 ${p.source_task_id}`);
  if (p.developer) srcBits.push(`研发 ${p.developer}`);
  if (p.source_pulled_at) srcBits.push(`拉取于 ${p.source_pulled_at.slice(0, 16)}`);
  // 研发 / 来源任务是追责到人的关键信息，顶栏用独立徽标而不是埋在小字里
  $('srcTopBadge').hidden = !srcBits.length;
  $('srcTopBadge').textContent = srcBits.join(' · ');
  $('srcTopBadge').title = p.source_pulled_at
    ? `平台快照时间 ${p.source_pulled_at}；SHA-256 需求 ${p.source_req_sha256 || '—'}；口径 ${p.source_caliber_sha256 || '—'}；DDL ${p.source_ddl_sha256 || '—'}`
    : '从平台拉取时自动带入；报告同口径标注';
  $('pSub').textContent =
    `${p.stats.points} 个功能点 · ${p.stats.cases} 条用例 · ${p.stats.sql} 份 SQL`;
  // 只读是默认且推荐的模式；关掉后必须让人一眼看见
  const ro = p.readonly_mode !== false;
  $('roTopBadge').hidden = false;
  $('roTopBadge').textContent = ro ? '只读核查' : '含增删改';
  $('roTopBadge').className = 'tag ' + (ro ? 'pass' : 'fail');
  $('roTopBadge').title = ro ? '点击关闭只读模式（危险）' : '点击恢复只读模式';
  $('roTopBadge').style.cursor = 'pointer';
  $('roTopBadge').onclick = toggleReadonly;
  $('bPoints').textContent = p.stats.points;
  $('bCases').textContent = p.stats.cases;
  $('bSql').textContent = p.stats.sql;
  syncTopPipe();
  $('btnRun').disabled = p.stats.sql === 0;
  const conn = p.db_conn || {};
  const configured = !!(conn.host && conn.host.trim());
  // 置灰必须带原因，否则看起来像功能坏了
  $('btnRun').title = p.stats.sql === 0 ? '请先生成 SQL（「用例」页或右上角一键生成）'
    : (configured ? '在目标库上执行全部用例，默认整体回滚' : '未配置连接，将使用内置演示库执行');
  // 状态只说'配没配'，'会用演示库'由下方黄框讲，避免两处重复
  $('dbConnState').textContent = configured ? (p.db_conn_desc || '已配置') : '未配置连接';
  $('dbConnState').className = 'conn-state' + (configured ? '' : ' unset');
  syncQVerify();
  updateDbTarget();
  // 方言跟着目标库类型走，不再单独选择：一处配置、一个真相源
  const dl = (S.meta.dialects.find((d) => d.code === p.dialect) || {}).label || p.dialect;
  const dbEl = $('navDbState');
  if (dbEl) {
    dbEl.textContent = dl;
    dbEl.classList.toggle('ok', configured);
    dbEl.classList.toggle('warn', !configured);
  }
  const dbItem = $('navDb');
  if (dbItem) {
    // 折叠/窄屏只剩图标时状态不能丢：绿点=连接已配置，琥珀点=未配置，
    // 与执行页 dbConnState 同一个 configured 真相源
    dbItem.classList.toggle('ok', configured);
    dbItem.classList.toggle('warn', !configured);
    dbItem.title = `当前生成 ${dl} 方言 SQL，点击可改类型或配置连接`;
  }
  // 导航显示当前项目选中的模型（模型库里的一条）
  const mpName = p.model_profile_name || '';
  const mpMode = p.model_profile_mode || '';
  const llmEl = $('navLlmState');
  const llmItem = $('navLlm');
  if (mpName) {
    const mock = mpMode === 'mock';
    if (llmEl) { llmEl.textContent = mpName; llmEl.classList.toggle('warn', mock); llmEl.classList.toggle('ok', !mock); }
    // 离线引擎是兜底选项，用黄色提醒"现在生成质量会打折"
    if (llmItem) {
      llmItem.classList.toggle('warn', mock);
      llmItem.classList.toggle('ok', !mock);
      llmItem.title = `模型配置：${mpName}${mock ? '（离线引擎）' : ''}，点击管理`;
    }
  } else {
    // 老项目可能还停在项目内配置上，标出来让人知道该迁到模型库
    const legacy = !!(p.llm_base_url || '').trim();
    if (llmEl) { llmEl.textContent = legacy ? '项目内配置' : '未配置'; llmEl.classList.add('warn'); llmEl.classList.remove('ok'); }
    if (llmItem) { llmItem.classList.add('warn'); llmItem.classList.remove('ok'); llmItem.title = legacy ? '模型配置：项目内配置（建议迁到模型库），点击管理' : '模型配置：未配置，点击新增'; }
  }
  $('inName').value = p.name;
  $('inRehearsal').checked = !!p.is_rehearsal;
  $('inReq').value = p.req_text || '';
  $('inDdl').value = p.ddl_text || '';
  $('inRules').value = p.rule_notes || '';
  [['btnDel', '归档当前项目（执行记录与报告保留）'],
   ['btnRePoints', ''], ['btnGenCases', ''], ['btnReCases', ''], ['btnGenSql', ''], ['btnReSql', '']]
    .forEach(([k, tip]) => { const b = $(k); if (b) { b.disabled = false; b.title = tip; } });
  $('btnDeliver').href = `/api/projects/${p.id}/deliver`;
  $('btnExpSql').href = `/api/projects/${p.id}/export/sql`;
  $('btnExpMd').href = `/api/projects/${p.id}/export/md`;
  ['btnDeliver', 'btnExpSql', 'btnExpMd'].forEach((k) => {
    $(k).classList.remove('is-disabled');
    $(k).title = '';
  });
  $('ddlPreview').textContent = (p.ddl_parsed && p.ddl_parsed.summary) || '';
  // 横幅：非审计提示用落库快照，审计结论用实时结果；审计异步拉取后回填横幅
  renderTopBanner();
  loadAudit().then(() => {
    if (!S.cur || S.cur.id !== p.id) return;
    renderTopBanner();
    renderPoints();
    if (document.activeElement !== $('cfQ')) renderCases();
  });
  $('selTolType').value = p.default_tol_type || 'rel';
  $('inTolValue').value = p.default_tol_value ?? 0.001;
  renderInputSummary();
  syncTopPipe();
  renderPoints();
  renderCases();
  renderSql();
}

/* ---------------------------------------------------------------- 来源摘要
   生成过的项目再回到第 1 页，99% 是核对依据或改口径，不是重新贴文档。
   所以有产出时只看摘要，整屏输入框收进「编辑来源」里。 */
function ddlTableNames(text) {
  const out = [];
  const re = /create\s+table\s+(?:if\s+not\s+exists\s+)?([A-Za-z0-9_.$"]+)/gi;
  let m;
  while ((m = re.exec(text || ''))) out.push(m[1].replace(/["`]/g, ''));
  return Array.from(new Set(out));
}

function renderInputSummary() {
  const p = S.cur;
  const hasOut = !!(p && p.stats && p.stats.points);
  const summary = $('inputSummary');
  const editor = $('inputEditor');
  const editing = !!S.editingSource;

  if (!hasOut) {
    summary.hidden = true;
    editor.hidden = false;
    $('editorBar').hidden = true;
    $('howtoBox').hidden = false;
    $('nextStep').hidden = true;
    $('startGuide').hidden = !!p;
    return;
  }
  $('startGuide').hidden = true;

  summary.hidden = editing;
  editor.hidden = !editing;
  $('editorBar').hidden = !editing;
  $('howtoBox').hidden = editing;
  if (editing) { $('nextStep').hidden = true; return; }

  const req = p.req_text || '';
  $('srcMeta').textContent =
    `需求正文 ${req.length.toLocaleString()} 字 · ${p.ddl_parsed?.table_count || 0} 张表 · ` +
    `创建于 ${p.created_at}`;

  const limit = 180;
  $('srcReq').textContent = S.reqExpanded || req.length <= limit
    ? req : req.slice(0, limit).replace(/\s+$/, '') + ' …';
  $('srcReq').classList.toggle('expanded', S.reqExpanded);
  $('srcReqLen').textContent = `（${req.length.toLocaleString()} 字）`;
  $('srcReqMore').hidden = req.length <= limit;
  $('srcReqMore').textContent = S.reqExpanded ? '收起' : '展开全文';

  const names = ddlTableNames(p.ddl_text);
  $('srcTblMeta').textContent = names.length ? `（${names.length} 张）` : '';
  $('srcTables').innerHTML = names.length
    ? names.map((n) => `<span class="src-tbl mono">${esc(n)}</span>`).join('')
    : `<span class="muted">未识别到 CREATE TABLE</span>`;

  $('srcRules').textContent = (p.rule_notes || '').trim()
    ? `业务约束：${p.rule_notes.trim()}` : '业务约束：未设置';
  renderNextStep(p);
}

/* 首页下半屏只有一张来源卡，读完后该往哪走没有落点。
   用一条轻量「下一步」引导代替堆统计卡：按当前产出缺什么，指到对应页签。 */
function nextStepFor(p) {
  const st = p.stats || {};
  const pl = S.projects.find((x) => x.id === p.id) || {};
  const lr = pl.last_run;
  if (!st.points) {
    return { tab: 'points', btn: '查看功能点 →', title: '拆解功能点',
      hint: '从需求原文拆出可验证的数据变换点' };
  }
  if (!st.cases) {
    return { tab: 'points', btn: '查看功能点 →', title: '生成测试用例',
      hint: `已有 ${st.points} 个功能点，还没有测试用例` };
  }
  if (!st.sql) {
    return { tab: 'cases', btn: '查看用例 →', title: '生成验证 SQL',
      hint: `${st.cases} 条用例还没有对应 SQL` };
  }
  if (lr && lr.status === 'done') {
    return { tab: 'exec', btn: '查看结果 →', title: '查看执行结果与报告',
      hint: `最近一次${lr.is_demo ? '演示' : ''}：${runVerdict(lr).label} · ${lr.passed}/${lr.total} 通过` };
  }
  if (lr && lr.status === 'failed') {
    return { tab: 'exec', btn: '去执行 →', title: '重新执行验证',
      hint: '上次执行失败，检查连接后可重试' };
  }
  return { tab: 'exec', btn: '去执行 →', title: '执行验证',
    hint: `${st.sql} 份 SQL 待执行，演示库或目标库二选一` };
}

function renderNextStep(p) {
  const box = $('nextStep');
  if (!box) return;
  const step = nextStepFor(p);
  box.hidden = false;
  $('nsTitle').textContent = step.title;
  $('nsHint').textContent = step.hint;
  const btn = $('btnNextStep');
  btn.textContent = step.btn;
  btn.onclick = () => switchTab(step.tab);
}

function showSourceEditor(on) {
  S.editingSource = on;
  renderInputSummary();
  syncTopPipe();
  if (on) {
    document.querySelector('.panels')?.scrollTo({ top: 0 });
    $('inName').focus({ preventScroll: true });
  }
}

/* 从功能点卡片跳到原文并选中依据句。
   依据不可点等于不可查：卡片上写着"需求依据"，却要用户自己去 3000 字里翻，
   那这段引用就只是装饰。 */
window.locateEvidence = (fid) => {
  const fp = S.cur && S.cur.points.find((x) => x.id === fid);
  if (!fp || !fp.source_quote) return;
  showSourceEditor(true);
  switchTab('input');
  const ta = $('inReq');
  const raw = ta.value || '';
  let idx = raw.indexOf(fp.source_quote);
  let len = fp.source_quote.length;
  if (idx < 0) {
    const probe = fp.source_quote.slice(0, Math.min(12, fp.source_quote.length));
    idx = raw.indexOf(probe);
    len = probe.length;
  }
  if (idx < 0) {
    toast('原文里没找到这段依据，可能已被编辑过', 'err');
    return;
  }
  ta.focus({ preventScroll: true });
  ta.setSelectionRange(idx, idx + len);
  ta.scrollIntoView({ behavior: 'smooth', block: 'center' });
};

async function saveProject(thenGenerate, stage = 'points') {
  if (S.saving || guardGen()) return;
  const epoch = projectEpoch;
  const name = $('inName').value.trim() || '未命名需求';
  const body = {
    name,
    dialect: (S.cur && S.cur.dialect) || 'oracle',
    req_text: $('inReq').value,
    ddl_text: $('inDdl').value,
    rule_notes: $('inRules').value,
    llm_mode: S.cur ? (S.cur.llm_mode || 'mock') : 'mock',
    is_rehearsal: $('inRehearsal').checked,
  };
  if (!body.req_text.trim()) { toast('请先填写需求原文', 'err'); return; }
  if (!body.ddl_text.trim()) { toast('请填入表结构 DDL，否则无法生成可执行的 SQL', 'err'); return; }

  if (thenGenerate && S.cur && S.cur.stats.points) {
    const ok = await askConfirm({
      title: stage === 'all' ? '保存并重新生成' : '保存并重新拆分',
      text: `将使用当前表单内容，覆盖 ${S.cur.stats.points} 个功能点、${S.cur.stats.cases} 条用例和 ${S.cur.stats.sql} 份 SQL，含人工修改，无法撤销。`
        + (stage === 'all' && hasTargetDb(S.cur) ? `\n生成后将自动核查项目目标库：${S.cur.db_conn_desc || '已保存连接'}。` : ''),
      okText: '保存并继续',
      danger: true,
    });
    if (!ok) return;
  }

  if (epoch !== projectEpoch) return;
  S.saving = true;
  const btn = $('btnSave');
  busy(btn, true, '保存中');
  try {
    let p;
    if (S.cur) {
      p = await api(`/projects/${S.cur.id}`, {
        method: 'PATCH',
        body: JSON.stringify(body),
        headers: { 'If-Match': S.cur.updated_at || '' },
      });
    } else {
      p = await api('/projects', { method: 'POST', body: JSON.stringify(body) });
    }
    await refreshProjectCards();
    if (epoch !== projectEpoch) return;
    if (!await openProject(p.id, true)) return;
    if (thenGenerate) {
      await launchGenerate(p.id, stage);
    } else {
      toast('已保存', 'ok');
    }
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    S.saving = false;
    busy(btn, false);
    syncTopPipe();
  }
}

/* ---------------------------------------------------------------- 功能点 */
function dtuLabel(code) {
  const t = (S.meta?.dtu_types || []).find((x) => x.code === code);
  return t ? t.label : code;
}
function kindLabel(code) {
  const t = (S.meta?.assertion_kinds || []).find((x) => x.code === code);
  return t ? t.label : code;
}
function tolLabel(t, v) {
  if (!t || t === 'exact' || !v) return '精确';
  if (t === 'abs') return `±${v}`;
  return `±${(v * 100).toFixed(v * 100 < 1 ? 2 : 0)}%`;
}
const BASIS_LABEL = {
  derived_from_data: '造数推算', from_requirement: '需求原文',
  from_rules: '业务规则', from_dictionary: '数据字典', model_inferred: '模型推断',
};
function basisTag(basis) {
  if (!basis) return '<span class="tag warn">未标注</span>';
  if (basis === 'model_inferred') {
    return '<span class="tag warn" title="此值由模型推断，不是需求规定，需人工确认">模型推断</span>';
  }
  return `<span class="meta-txt">${esc(BASIS_LABEL[basis] || basis)}</span>`;
}

const COV_TAG_CLS = {
  covered: 'pass', suspect: 'warn', case_only: 'warn', missing: 'fail', manual: 'gray',
};

function renderCoveragePanel(cov) {
  const s = (cov && cov.summary) || {};
  const pts = (cov && cov.points) || [];
  if (!pts.length) return '';
  const body = pts.map((pt) => {
    const rs = pt.rule_stats || {};
    const cs = pt.column_stats || {};
    const autoRows = (pt.auto_rules || []).map((r) => `<tr>
      <td><b>${esc(r.label)}</b><div class="mono muted" style="font-size:11px">${esc(r.slot)}</div></td>
      <td class="mono">${esc((r.rule_ids || []).slice(0, 6).map((i) => `rule#${i}`).join('、') || '—')}</td>
      <td><span class="tag ${COV_TAG_CLS[r.status] || 'gray'}">${esc(r.status_label)}</span></td>
      <td class="mono">${esc((r.case_codes || []).join('、') || '—')}</td>
      <td class="muted">${esc(r.note || '—')}</td>
    </tr>`).join('');
    const manRows = (pt.manual_rules || []).map((m) => `<tr class="cov-manual-row">
      <td>${esc(m.label)}</td>
      <td class="mono">rule#${esc(m.rule_id)}</td>
      <td><span class="tag gray">${esc(m.status_label)}</span></td>
      <td class="mono">—</td>
      <td class="muted">${esc(m.rule_desc || m.reason || '')}</td>
    </tr>`).join('');
    const ruleTable = (autoRows || manRows)
      ? `<div class="tablewrap"><table><thead><tr>
          <th style="width:170px">规则槽位 / 检查项</th><th style="width:110px">规则行</th>
          <th style="width:100px">状态</th><th style="width:100px">关联用例</th><th>说明 / SQL语义核对</th>
        </tr></thead><tbody>${autoRows}${manRows}</tbody></table></div>`
      : `<div class="muted small" style="padding:6px 0">未识别出对应数据分层（目标表/源表未含 FDM/ADM/IDM/SIL/SDM 前缀）或该层无启用规则。</div>`;

    let colBlock = '';
    if (!pt.target_table_found) {
      colBlock = `<div class="muted small">DDL 中未找到目标表 ${esc(pt.target_table || '（未填目标表）')} 的字段定义。</div>`;
    } else {
      const unc = pt.uncovered_columns || [];
      const uncLine = unc.length
        ? `<div class="cov-unc"><b>0 覆盖字段（${unc.length} 列，待结合口径确认）：</b>${unc.map((n) => `<span class="tag warn mono">${esc(n)}</span>`).join(' ')}</div>`
        : `<div class="cov-unc ok">目标表全部 ${cs.total} 列均已被断言 SQL 显式覆盖。</div>`;
      const chips = (pt.columns || []).map((c) => {
        const cases = (c.cases || []).map((x) => `${x.code}·${x.label}`).join(' / ');
        let stdTag = '';
        if (c.std_status === 'code_std_missing' || c.std_status === 'code_table_missing') {
          stdTag = `<span class="tag fail" title="${esc(c.std_note || '')}">码值标准不存在</span>`;
        } else if (c.std_status === 'field_missing') {
          stdTag = `<span class="tag gray" title="${esc(c.std_note || '')}">字典未命中</span>`;
        } else if (c.semantic_status === 'mismatch') {
          stdTag = `<span class="tag fail" title="${esc((c.semantic_issues || []).join('；'))}">语义冲突</span>`;
        } else if (c.range_issues && c.range_issues.length) {
          stdTag = `<span class="tag fail" title="${esc(c.range_issues.join('；'))}">码值越界</span>`;
        }
        return `<div class="cov-col ${c.covered ? 'hit' : 'miss'}" title="${esc(c.std_note || c.comment || c.type_raw || '')}">
          <span class="mono cov-col-nm">${esc(c.name)}</span>
          ${c.is_pk ? '<span class="tag blue">PK</span>' : ''}
          <span class="tag ${c.covered ? 'pass' : 'warn'}">${c.covered ? '已覆盖' : '0覆盖'}</span>
          ${stdTag}
          ${cases ? `<span class="cov-col-cases mono">${esc(cases)}</span>` : ''}
        </div>`;
      }).join('');
      colBlock = `${uncLine}<div class="cov-cols">${chips}</div>`;
    }

    return `<div class="cov-fp">
      <div class="cov-fp-hd">
        <span class="tag blue">#${esc(pt.seq)}</span>
        <b>${esc(pt.name)}</b>
        <span class="tag gray">${esc(pt.layer_label || '未识别分层')}</span>
        ${pt.target_table ? `<span class="mono muted">→ ${esc(pt.target_table)}</span>` : ''}
        <span class="cov-fp-stat">规则 ${rs.covered ?? 0}/${rs.total ?? 0}${rs.manual ? `（人工 ${rs.manual}）` : ''} · 字段 ${pt.target_table_found ? `${cs.covered}/${cs.total}` : '—'}</span>
      </div>
      <div class="cov-sub">规则遍历对账</div>
      ${ruleTable}
      <div class="cov-sub">目标表字段覆盖矩阵</div>
      ${colBlock}
    </div>`;
  }).join('');

  let stdSection = '';
  const sd = s.std_dict || {};
  if (sd.sdm_tables) {
    if (!sd.loaded) {
      stdSection = `<div class="cov-fp"><div class="cov-sub">SDM 标准数据字典对账</div>
        <div class="muted small">检测到 SDM 目标表，但尚未导入全局标准数据字典（请点击左侧「配置 → 数据字典」导入报送 Excel）。</div></div>`;
    } else {
      const sdCls = {
        code_ok: 'pass', field_ok: 'pass',
        code_std_missing: 'fail', code_table_missing: 'fail',
        field_missing: 'warn',
      };
      const semLbl = {
        checked_ok: '语义一致', mismatch: '语义冲突',
        available: '代码表有语义', skipped: '无语义已跳过',
      };
      const rows = (sd.tables || []).flatMap((t) => (t.columns || []).map((c) => {
        const cls = sdCls[c.status] || 'gray';
        const cat = c.code_category ? `${c.code_category}（${c.code_count}项）` : '—';
        const sem = c.is_code_col ? (semLbl[c.semantic_status] || '—') : '—';
        return `<tr>
          <td class="mono">${esc(t.table_name)}</td>
          <td class="mono">${esc(c.name)}</td>
          <td>${esc(c.std_cn || '—')}</td>
          <td>${esc(c.std_type || c.std_format || '—')}</td>
          <td>${esc(cat)}</td>
          <td><span class="tag ${cls}">${esc(c.status_label || '—')}</span></td>
          <td>${esc(sem)}</td>
          <td class="muted">${esc(c.note || '—')}</td>
        </tr>`;
      })).join('');
      stdSection = `<div class="cov-fp">
        <div class="cov-fp-hd">
          <b>SDM 标准数据字典对账</b>
          <span class="cov-fp-stat">${esc((sd.text || '').replace(/^（|）$/g, ''))}</span>
        </div>
        <div class="tablewrap"><table><thead><tr>
          <th style="width:150px">目标表</th><th style="width:150px">字段英文名</th>
          <th style="width:110px">标准中文名</th><th style="width:80px">类型</th>
          <th style="width:140px">代码分类</th><th style="width:110px">字典状态</th>
          <th style="width:96px">语义校验</th><th>说明</th>
        </tr></thead><tbody>${rows}</tbody></table></div>
      </div>`;
    }
  }

  return `<div class="cov-panel">
    ${s.mode_note ? `<div class="cov-mode-note">${esc(s.mode_note)}</div>` : ''}
    ${body}
    ${stdSection}
    <div class="cov-caliber">口径：规则遍历分母仅含适用分层下的自动规则槽位，仅人工核查项单独计列不混入分母；目标表字段覆盖在项目级按唯一物理目标表去重统计（表级 COUNT(*) 不计为全列覆盖）。</div>
  </div>`;
}

function renderCoverageStrip(cov) {
  if (!cov || !cov.summary) return '';
  const s = cov.summary;
  const rCls = !s.rule_slots_total ? 'gray'
    : (s.rule_slots_missing ? 'fail'
      : ((s.rule_slots_suspect || s.rule_slots_case_only) ? 'warn' : 'pass'));
  const cCls = !s.columns_total ? 'gray' : (s.columns_uncovered ? 'warn' : 'pass');
  const sd = s.std_dict || {};
  let sdBadge = '';
  if (sd.sdm_tables) {
    const sdCls = !sd.loaded ? 'warn'
      : ((sd.code_missing || sd.semantic_mismatch || sd.range_issues) ? 'fail'
        : (sd.field_missing ? 'warn' : 'pass'));
    sdBadge = `<span class="cov-m"><span class="cov-k">标准字典</span><span class="tag ${sdCls}">${esc((sd.text || '').replace(/^（|）$/g, '') || '已关联')}</span></span>`;
  }
  return `<div class="cov-strip">
    <div class="cov-metrics">
      <span class="cov-m"><span class="cov-k">规则遍历</span><span class="tag ${rCls}">${esc(s.rule_text)}</span></span>
      <span class="cov-m"><span class="cov-k">目标表字段覆盖</span><span class="tag ${cCls}">${esc(s.column_text)}</span></span>
      ${sdBadge}
      ${s.mode_note ? `<span class="muted small">${esc(s.mode_note)}</span>` : ''}
    </div>
    <button class="btn btn-sm cov-toggle" type="button" onclick="toggleCoverageProof()">${S.covOpen ? '收起遍历覆盖证明 ▴' : '展开遍历覆盖证明 ▾'}</button>
  </div>${S.covOpen ? renderCoveragePanel(cov) : ''}`;
}

window.toggleCoverageProof = () => {
  S.covOpen = !S.covOpen;
  renderPoints();
  if (document.activeElement !== $('cfQ')) renderCases();
};

function renderAuditBar() {
  const a = S.audit;
  if (!a) return '';
  const errs = a.errors || [], warns = a.warnings || [];
  const ok = !errs.length && !warns.length;
  const pctV = Math.round((a.evidence_ratio || 0) * 100);
  const items = [...errs, ...warns].slice(0, 4).map((f) =>
    `<li><b>${f.level === 'error' ? '无依据' : '可疑'}</b>　${esc(f.ref)}：${esc(f.message)}</li>`).join('');
  return `<div class="audit-bar ${ok ? 'ok' : (errs.length ? 'bad' : 'warn')}">
    <div class="ab-head">
      <span class="ab-pct">${pctV}%</span>
      <span class="ab-t">可追溯性</span>
      <span class="ab-s">${esc(a.summary)}</span>
    </div>
    ${items ? `<ul class="ab-list">${items}</ul>` : ''}
    ${renderCoverageStrip(a.coverage)}
  </div>`;
}

const dimLabel = {
  normal: '正常流程', boundary: '边界值', exception: '异常脏数据',
  reconcile: '勾稽对账', idempotent: '幂等重跑', timeliness: '时效时序', numeric: '数值精度',
  // 只读核查维度
  not_null: '非空完整性', unique: '业务键唯一', domain: '码值合法',
  coverage: '孤儿数据', compare: '比对一致',
  post_filter: '过滤结果', direction: '打标方向',
};

function renderPoints() {
  const p = S.cur;
  const box = $('pointsBody');
  if (!p || !p.points.length) {
    box.innerHTML = `<div class="empty"><b>还没有功能点</b>在「需求与表」页上传文档后点「导入并生成」，或直接点右上角「一键生成」</div>`;
    return;
  }
  box.innerHTML = renderAuditBar() + `<div class="card-bd">` + p.points.map((fp) => `
    <div class="fp" data-fid="${fp.id}">
      <button type="button" class="fp-hd" onclick="toggleFp(${fp.id})">
        <span class="fp-seq">${fp.seq}</span>
        <span class="fp-title">
          <span class="nm" style="display:block">${esc(fp.name)}</span>
          <span class="sub" style="display:block">
            <span class="tag blue">${esc(dtuLabel(fp.dtu_type))}</span>
            ${fp.module ? `<span class="tag">${esc(fp.module)}</span>` : ''}
            <span class="tag ${fp.priority === 'P0' ? 'warn' : 'gray'}">${esc(fp.priority)}</span>
            ${fp.target_table ? `<span class="mono muted">→ ${esc(fp.target_table)}</span>` : ''}
          </span>
        </span>
      </button>
      <div class="fp-bd">
        <div class="logic">${esc(fp.logic_summary)}</div>
        <div class="kv"><span class="k">源表</span><span class="v mono">${esc((fp.source_tables || []).join(', ') || '—')}</span></div>
        <div class="kv"><span class="k">目标表</span><span class="v mono">${esc(fp.target_table || '—')}</span></div>
        <div class="kv"><span class="k">断言角度</span><span class="v">${(fp.assertion_hints || []).map((h) => `<span class="tag">${esc(kindLabel(h))}</span>`).join(' ') || '—'}</span></div>
        ${fp.source_quote
          ? `<div class="kv"><span class="k">需求依据</span><span class="v muted">「${esc(fp.source_quote)}」
              <button class="lnk" onclick="locateEvidence(${fp.id})">定位原文 →</button></span></div>`
          : `<div class="kv"><span class="k">需求依据</span><span class="v" style="color:var(--warn)">未标注（无法确认来自需求还是推断）</span></div>`}
        <div style="margin-top:8px; display:flex; gap:6px">
          <button class="btn btn-sm" onclick="editPoint(${fp.id})">编辑</button>
          <button class="btn btn-sm btn-danger" onclick="delPoint(${fp.id})">删除</button>
        </div>
      </div>
    </div>`).join('') + `</div>`;
}

window.toggleFp = (id) => {
  const el = document.querySelector(`.fp[data-fid="${id}"]`);
  if (el) el.classList.toggle('open');
};

window.editPoint = async (id) => {
  if (guardGen()) return;
  const fp = S.cur.points.find((x) => x.id === id);
  if (!fp) return;
  openEditModal({
    title: `编辑功能点 ${fp.seq}`,
    fields: [
      { key: 'name', label: '功能点名称', value: fp.name },
      { key: 'logic_summary', label: '变换逻辑', value: fp.logic_summary, multiline: true, rows: 5 },
    ],
    onSave: async (v) => {
      try {
        const fp = S.cur.points.find((x) => x.id === id);
        await api(`/points/${id}`, {
          method: 'PATCH',
          body: JSON.stringify(v),
          headers: { 'If-Match': (fp && fp.updated_at) || '' },
        });
        await openProject(S.cur.id);
        toast('已更新', 'ok');
      } catch (e) { toast(e.message, 'err'); }
    },
  });
};

window.delPoint = async (id) => {
  if (guardGen()) return;
  const okDel = await askConfirm({
    title: '删除功能点',
    text: '该功能点及其下的用例、SQL 会一并删除，不可恢复。',
    okText: '删除',
    danger: true,
  });
  if (!okDel) return;
  try {
    await api(`/points/${id}`, { method: 'DELETE' });
    await openProject(S.cur.id);
    toast('已删除', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

/* ---------------------------------------------------------------- 用例 */
function caseFilterActive() {
  const f = S.caseFilter;
  return !!(f.q.trim() || f.fp || f.dim);
}

/* 筛选条件只在有变化时写回控件：搜索框每次按键都会重渲染列表，
   若把同样的值再赋回去，光标会跳到末尾。 */
function syncCaseFilters(p) {
  $('casesFilter').hidden = false;

  const fpOpts = ['<option value="">全部功能点</option>']
    .concat(p.points.filter((fp) => fp.cases.length)
      .map((fp) => `<option value="${fp.id}">${esc(fp.seq)} ${esc(fp.name)}</option>`))
    .join('');
  if ($('cfFp').innerHTML !== fpOpts) $('cfFp').innerHTML = fpOpts;

  const dims = [];
  p.points.forEach((fp) => fp.cases.forEach((c) => {
    if (c.dimension && !dims.includes(c.dimension)) dims.push(c.dimension);
  }));
  const dimOpts = ['<option value="">全部维度</option>']
    .concat(dims.map((d) => `<option value="${esc(d)}">${esc(dimLabel[d] || d)}</option>`))
    .join('');
  if ($('cfDim').innerHTML !== dimOpts) $('cfDim').innerHTML = dimOpts;

  const f = S.caseFilter;
  // 功能点被删后残留的 id 会让列表整页空白，这里兜底归零
  if (f.fp && !p.points.some((fp) => String(fp.id) === f.fp && fp.cases.length)) f.fp = '';
  if (f.dim && !dims.includes(f.dim)) f.dim = '';
  if ($('cfFp').value !== f.fp) $('cfFp').value = f.fp;
  if ($('cfDim').value !== f.dim) $('cfDim').value = f.dim;
  if (document.activeElement !== $('cfQ') && $('cfQ').value !== f.q) $('cfQ').value = f.q;
}

function renderCases() {
  const p = S.cur;
  const box = $('casesBody');
  if (!p || !p.stats.cases) {
    $('casesFilter').hidden = true;
    box.innerHTML = `<div class="empty"><b>还没有用例</b>在「功能点」页点「生成测试用例」，或直接点右上角「一键生成」</div>`;
    return;
  }
  syncCaseFilters(p);

  const f = S.caseFilter;
  const q = f.q.trim().toLowerCase();
  const hit = (c) => (!f.dim || c.dimension === f.dim)
    && (!q || [c.case_code, c.title, c.expected_desc, c.precondition]
      .some((v) => String(v || '').toLowerCase().includes(q)));

  let matched = 0;
  const groups = [];
  p.points.forEach((fp) => {
    if (!fp.cases.length) return;
    if (f.fp && String(fp.id) !== f.fp) return;
    const cases = fp.cases.filter(hit);
    if (!cases.length) return;
    matched += cases.length;
    groups.push({ fp, cases });
  });

  $('cfCount').textContent = `显示 ${matched} / ${p.stats.cases} 条`;
  $('cfReset').disabled = !caseFilterActive();

  if (!groups.length) {
    box.innerHTML = `<div class="empty"><b>没有匹配的用例</b>换个关键字，或点「清空筛选」查看全部</div>`;
    return;
  }

  const covBanner = (S.audit && S.audit.__pid === p.id && S.audit.coverage)
    ? `<div class="audit-bar cov-only">${renderCoverageStrip(S.audit.coverage)}</div>` : '';
  let html = covBanner + '<div class="card-bd cases-wrap">';
  groups.forEach(({ fp, cases }) => {
    html += `<div class="case-grp">
      <div class="case-grp-hd">
        <span class="tag blue">${fp.seq}</span> ${esc(fp.name)}
        ${cases.length !== fp.cases.length
          ? `<span class="muted small">（${cases.length} / ${fp.cases.length} 条）</span>` : ''}
      </div>
      <div class="tablewrap"><table><thead><tr>
        <th style="width:68px">编号</th><th>用例标题</th><th style="width:86px">维度</th>
        <th style="width:116px">断言 / 容差</th>
        <th style="width:92px">预期值</th><th style="width:78px">依据</th><th style="width:52px">级别</th>
        <th style="width:88px">操作</th>
      </tr></thead><tbody>
      ${cases.map((c) => `<tr>
        <td class="mono nowrap">${esc(c.case_code)}</td>
        <td>${esc(c.title)}
          ${(c.slot || '').startsWith('rule.') ? `<span class="tag blue" title="来自内置规则库槽位 ${esc(c.slot)}，可在「规则库」页查看规则">规则</span>` : ''}
          <div class="case-desc">${esc(c.expected_desc)}</div>
        </td>
        <td class="meta-txt nowrap">${esc(dimLabel[c.dimension] || c.dimension)}</td>
        <td>
          <div class="meta-txt">${esc(kindLabel(c.assertion_kind))}</div>
          <div class="meta-sub mono">${esc(tolLabel(c.tolerance_type, c.tolerance_value))}</div>
        </td>
        <td class="mono">${esc(c.expected_value || '—')}</td>
        <td class="nowrap">${basisTag(c.value_basis)}</td>
        <td>${c.priority === 'P0' ? '<span class="tag warn">P0</span>' : `<span class="meta-txt muted">${esc(c.priority)}</span>`}</td>
        <td class="nowrap">
          <button class="btn btn-sm" onclick="editCase(${c.id})">编辑</button>
          <button class="btn btn-sm btn-danger" onclick="delCase(${c.id})">删除</button>
        </td>
      </tr>`).join('')}
      </tbody></table></div>
    </div>`;
  });
  html += '</div>';
  box.innerHTML = html;
}

window.editCase = (cid) => {
  if (guardGen()) return;
  const p = S.cur;
  if (!p) return;
  let target = null;
  for (const fp of p.points) {
    const c = fp.cases.find((x) => x.id === cid);
    if (c) { target = c; break; }
  }
  if (!target) return;
  openEditModal({
    title: `编辑用例 ${target.case_code}`,
    fields: [
      { key: 'title', label: '用例标题', value: target.title },
      { key: 'expected_desc', label: '预期说明', value: target.expected_desc,
        multiline: true, rows: 3 },
      { key: 'expected_value', label: '期望值', value: target.expected_value,
        hint: '勾稽类留空，执行时取源表合计' },
      { key: 'tolerance_type', label: '容差类型', value: target.tolerance_type,
        hint: 'exact 精确 / abs 绝对 / rel 相对' },
      { key: 'tolerance_value', label: '容差值', value: target.tolerance_value,
        hint: 'exact 填 0' },
      { key: 'priority', label: '优先级', value: target.priority, hint: 'P0 / P1 / P2' },
    ],
    onSave: async (v) => {
      try {
        const body = { ...v, tolerance_value: Number(v.tolerance_value || 0) };
        await api(`/cases/${cid}`, {
          method: 'PATCH',
          body: JSON.stringify(body),
          headers: { 'If-Match': (target && target.updated_at) || '' },
        });
        await openProject(p.id);
        toast('用例已更新', 'ok');
      } catch (e) { toast(e.message, 'err'); }
    },
  });
};

window.delCase = async (cid) => {
  if (guardGen()) return;
  const ok = await askConfirm({
    title: '删除用例',
    text: '该用例及其 SQL 会一并删除，不可恢复。',
    okText: '删除', danger: true,
  });
  if (!ok) return;
  try {
    await api(`/cases/${cid}`, { method: 'DELETE' });
    await openProject(S.cur.id);
    toast('已删除', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

/* ---------------------------------------------------------------- SQL */
S.sqlFilter = '';
S.sqlExpandedAll = false;

function renderSql() {
  const p = S.cur;
  const box = $('sqlBody');
  const fbar = $('sqlFilter');
  if (p && $('roBadge')) {
    const ro = p.readonly_mode !== false;
    $('roBadge').textContent = ro ? '只读核查（仅 SELECT）' : '造数模式（含增删改）';
    $('roBadge').className = 'tag ' + (ro ? 'pass' : 'fail');
  }
  if (!p || !p.stats.sql) {
    if (fbar) fbar.hidden = true;
    box.innerHTML = `<div class="empty"><b>还没有 SQL</b>在「用例」页点「生成 SQL」，或直接点右上角「一键生成」</div>`;
    return;
  }
  if (fbar) fbar.hidden = false;
  const q = (S.sqlFilter || '').trim().toLowerCase();
  const groups = [];
  let matched = 0;
  p.points.forEach((fp) => {
    const withSql = fp.cases.filter((c) => {
      if (!c.script) return false;
      if (!q) return true;
      const sc = c.script;
      return [c.case_code, c.title, sc.assert_sql, sc.setup_sql, sc.act_sql, sc.notes]
        .some((v) => String(v || '').toLowerCase().includes(q));
    });
    if (withSql.length) {
      matched += withSql.length;
      groups.push({ fp, cases: withSql });
    }
  });
  if ($('sqlCount')) $('sqlCount').textContent = `显示 ${matched} / ${p.stats.sql} 条`;
  const toggleBtn = $('btnSqlToggleAll');
  if (toggleBtn) toggleBtn.textContent = S.sqlExpandedAll ? '全部收起' : '全部展开';
  if (!groups.length) {
    box.innerHTML = `<div class="empty"><b>没有匹配的 SQL</b>换个编号、标题或关键字试试</div>`;
    return;
  }
  const collapseByDefault = matched > 5 && !S.sqlExpandedAll;
  let seenFirst = false;
  let html = '<div class="card-bd">';
  groups.forEach(({ fp, cases }) => {
    html += `<div class="sql-grp">
      <div class="sql-grp-hd"><span class="tag blue">${fp.seq}</span> ${esc(fp.name)}</div>`;
    cases.forEach((c) => {
      const sc = c.script;
      const warn = (sc.lint_warnings || []);
      const isOpen = !collapseByDefault || warn.length > 0 || !seenFirst;
      seenFirst = true;
      html += `<div class="fp sql-fp${isOpen ? ' open' : ''}">
        <button type="button" class="fp-hd sql-hd" onclick="this.parentNode.classList.toggle('open')">
          <span class="fp-seq sql-seq">${esc(c.case_code)}</span>
          <span class="fp-title"><span class="nm sql-nm">${esc(c.title)}</span></span>
          ${warn.length ? `<span class="tag warn">${warn.length} 项提示</span>` : '<span class="tag pass">方言通过</span>'}
        </button>
        <div class="fp-bd sql-bd">
          ${sc.setup_sql ? sqlBlock('造数 setup', sc.setup_sql) : ''}
          ${sc.act_sql ? sqlBlock('触发加工 act', sc.act_sql) : ''}
          ${sqlBlock('断言 assert（须返回 actual / expected / verdict）', sc.assert_sql)}
          ${sc.teardown_sql ? sqlBlock('清理 teardown', sc.teardown_sql) : ''}
          ${warn.length ? `<div class="sql-warn">方言提示：${warn.map(esc).join('；')}</div>` : ''}
          ${sc.notes ? `<div class="muted small sql-note">${esc(sc.notes)}</div>` : ''}
          ${sc.basis ? `<div class="muted small sql-note">依据：${esc(sc.basis)}</div>` : ''}
          <div class="sql-acts">
            <button type="button" class="btn btn-sm" onclick="editScript(${sc.id})">编辑 SQL</button>
          </div>
        </div>
      </div>`;
    });
    html += '</div>';
  });
  html += '</div>';
  box.innerHTML = html;
}

function sqlBlock(label, sql) {
  return `<div class="sqlbox">
    <div class="sqlbox-hd">
      <span>${esc(label)}</span>
      <button type="button" class="btn-copy" onclick="copySqlBox(this)">复制</button>
    </div>
    <pre>${esc(sql)}</pre>
  </div>`;
}

window.copySqlBox = async (btn) => {
  const pre = btn.closest('.sqlbox')?.querySelector('pre');
  if (!pre) return;
  const text = pre.textContent || '';
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
    } else {
      const ta = document.createElement('textarea');
      ta.value = text; ta.style.position = 'fixed'; ta.style.opacity = '0';
      document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove();
    }
    const old = btn.textContent;
    btn.textContent = '已复制';
    setTimeout(() => { btn.textContent = old; }, 1200);
  } catch (e) { toast('复制失败，请手动选中复制', 'err'); }
};

if ($('sqlQ')) {
  let sqlQTimer = null;
  $('sqlQ').addEventListener('input', () => {
    clearTimeout(sqlQTimer);
    sqlQTimer = setTimeout(() => { S.sqlFilter = $('sqlQ').value; renderSql(); }, 180);
  });
}
if ($('btnSqlToggleAll')) {
  $('btnSqlToggleAll').onclick = () => {
    S.sqlExpandedAll = !S.sqlExpandedAll;
    renderSql();
  };
}

window.editScript = async (sid) => {
  if (guardGen()) return;
  const p = S.cur;
  let sc = null, tc = null;
  p.points.forEach((fp) => fp.cases.forEach((c) => {
    if (c.script && c.script.id === sid) { sc = c.script; tc = c; }
  }));
  if (!sc) return;
  openEditModal({
    title: `编辑 SQL ${tc ? tc.case_code : ''}`.trim(),
    fields: [
      { key: 'setup_sql', label: '造数 SQL（setup）', hint: '只读核查模式下应为空',
        value: sc.setup_sql, multiline: true, rows: 4 },
      { key: 'act_sql', label: '触发加工 SQL（act）', hint: '可留空',
        value: sc.act_sql, multiline: true, rows: 4 },
      { key: 'assert_sql', label: '断言 SQL（assert）', hint: '必须返回 actual / expected / verdict',
        value: sc.assert_sql, multiline: true, rows: 6 },
      { key: 'teardown_sql', label: '清理 SQL（teardown）', hint: '可留空',
        value: sc.teardown_sql, multiline: true, rows: 3 },
    ],
    onSave: async (v) => {
      try {
        await api(`/scripts/${sid}`, { method: 'PATCH', body: JSON.stringify(v) });
        await openProject(p.id);
        toast('SQL 已更新并重新体检', 'ok');
      } catch (e) { toast(e.message, 'err'); }
    },
  });
};

/* ---------------------------------------------------------------- 生成动作 */
/* ---------------------------------------------------------------- 一键生成（后台）
   生成一律走后台任务：点完即返回，页面不锁死，可以同时发起别的任务。
   实时进度在左侧任务卡片上看（后端按阶段上报），完成后自动刷新项目产出。 */

/* 项目有没有配可用的目标库。配了才在生成后自动跑核查 ——
   没配的时候自动跑等于偷偷用了演示库，用户会以为自己的库通过了。 */
function hasTargetDb(p) {
  const c = (p && p.db_conn) || {};
  return !!(c.host && String(c.host).trim());
}

async function launchGenerate(pid, stage) {
  const live = liveTaskFor(pid);
  if (live) {
    toast(liveBusyTip(live), '');
    return null;
  }
  const r = await api(`/projects/${pid}/generate/async?stage=${stage}`, { method: 'POST' });
  // 快任务可能在第一次轮询之前结束，也必须触发一次终态刷新。
  taskSeen[r.task_id] = 'queued';
  toast('已加入左侧任务列表，可继续添加其他任务并发执行', 'ok');
  refreshTasks();
  return r;
}

async function genStep(kind) {
  if (!S.cur) return;
  const stage = { points: 'points', cases: 'cases', sql: 'sql', pipe: 'all' }[kind];
  const p = S.cur, epoch = projectEpoch;
  if (hasUnsaved()) {
    switchTab('input');
    toast('来源有未保存的修改，请先保存并生成，或放弃修改。', 'err');
    return;
  }
  const impact = kind === 'cases' && p.stats.cases ? `${p.stats.cases} 条用例和关联的 ${p.stats.sql} 份 SQL`
    : kind === 'sql' && p.stats.sql ? `${p.stats.sql} 份 SQL` : '';
  if (impact && !await askConfirm({ title: '确认重新生成', danger: true, okText: '覆盖并生成',
    text: `将覆盖「${p.name}」的 ${impact}，含人工修改，无法撤销。` })) return;
  if (epoch !== projectEpoch) return;
  try {
    const task = await launchGenerate(p.id, stage);
    if (task && epoch === projectEpoch && kind !== 'pipe') switchTab(kind);
  } catch (e) { toast(e.message, 'err'); }
}

function renderWarnings(list, title, cls = 'warn') {
  const box = $('globalWarn');
  if (!list || !list.length) { box.innerHTML = ''; return; }
  const head = `<b>${esc(title || `生成提示（${list.length} 条）`)}</b>`;
  const close = `<button class="closex" aria-label="关闭本次提示" onclick="document.getElementById('globalWarn').innerHTML=''">×</button>`;
  // 一条提示没必要给折叠入口：直接压成一行摘要，省掉一块常年占屏的黄色横幅
  if (list.length === 1) {
    box.innerHTML = `<div class="gw-wrap"><div class="notice ${cls} gw one">${head}<span class="gw-peek">${esc(list[0])}</span></div>${close}</div>`;
    return;
  }
  // 多条：默认收起成一行（标题 + 首条摘要 + 条数），点开看全部；出错（bad）时直接展开
  const open = cls === 'bad' ? ' open' : '';
  box.innerHTML = `<div class="gw-wrap"><details class="notice ${cls} gw"${open}>
    <summary>${head}<span class="gw-peek">${esc(list[0])}</span><span class="gw-cnt">共 ${list.length} 条</span></summary>
    <ul>${list.map((w) => `<li>${esc(w)}</li>`).join('')}</ul>
  </details>${close}</div>`;
}

/* 顶部横幅：只报生成事件与审计阻塞项，避免与功能点页实时审计条双重堆叠。 */
function renderTopBanner() {
  const p = S.cur;
  const stored = ((p && p.gen_warnings) || []).filter((w) => !/^可追溯性审计/.test(w));
  const a = (p && S.audit && S.audit.__pid === p.id) ? S.audit : null;
  const nErr = a ? (a.errors || []).length : 0;
  const lines = stored.slice();
  if (nErr > 0) lines.push(a.summary);
  if (!lines.length) { $('globalWarn').innerHTML = ''; return; }
  const cls = nErr > 0 ? 'bad' : 'warn';
  const base = nErr > 0 ? (stored.length ? '生成提示与审计阻断' : '可追溯性审计阻断') : '上次生成提示';
  const title = lines.length > 1 ? `${base}（${lines.length} 条）` : base;
  renderWarnings(lines, title, cls);
}

/* ---------------------------------------------------------------- 执行 */
async function runExec() {
  if (!S.cur) return;
  // 发起请求期间按钮置忙：网络慢时连点会叠出两个执行任务
  const btn = $('btnRun');
  const epoch = projectEpoch, pid = S.cur.id;
  const dsn = $('inDsn').value.trim();
  const target = dsn ? '临时连接（覆盖项目配置）' : hasTargetDb(S.cur) ? '已保存的目标库' : '内置演示库（不能作为业务验收依据）';
  if (!await askConfirm({ title: '确认执行目标', okText: '开始执行',
    text: `项目：${S.cur.name}\n目标：${target}\n${$('dbTarget').innerText}\n共 ${S.cur.stats.sql} 份 SQL` })) return;
  if (epoch !== projectEpoch || dsn !== $('inDsn').value.trim()) return;
  const seq = ++resultSeq;
  busy(btn, true, '发起中');
  try {
    const r = await api(`/projects/${pid}/execute/async`, {
      method: 'POST',
      body: JSON.stringify({ dsn, rollback: true, run_setup: true }),
    });
    taskSeen[r.task_id] = 'queued';
    if (seq !== resultSeq || epoch !== projectEpoch) { refreshTasks(); return; }
    $('backfillBody').replaceChildren();
    $('execBody').innerHTML = `<div class="empty">已转入后台执行（任务 #${r.task_id}），完成后这里自动出结果。进度在左侧任务列表看。</div>`;
    toast('执行已加入左侧任务列表，期间可操作其他任务', 'ok');
    refreshTasks();
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

// 与报告一致：异常 > 失败 > 未完成 > 全部通过。任务完成不等于业务验收通过。
function runVerdict(r) {
  if (r.status === 'running') return { label: '执行中', cls: 'gray' };
  if (r.errored || ['error', 'failed', 'interrupted'].includes(r.status)) return { label: '执行异常', cls: 'fail' };
  if (r.failed) return { label: '存在失败', cls: 'fail' };
  if (!r.total || r.skipped || r.passed !== r.total) return { label: '验证不完整', cls: 'warn' };
  return { label: '全部通过', cls: 'pass' };
}
function renderExec(r) {
  const total = r.total || 1;
  const rid = r.run_id || 0;
  const offline = r.trigger === 'offline';
  const verdict = runVerdict(r);
  const scope = offline ? '离线回填' : r.is_demo ? '演示库数据 · 不作为业务验收依据' : '目标库执行';
  const verified = Math.min(total, r.passed + r.failed + r.errored);
  const rank = { error: 0, fail: 1, skip: 2, pass: 3 };
  const rows = [...r.results].sort((a,b) => rank[a.verdict] - rank[b.verdict]);
  const html = `
    <div class="card run-result" style="margin-bottom:12px">
      <div class="card-hd">
        <h2><span class="tag ${verdict.cls}">${verdict.label}</span> ${scope}</h2>
        <div class="sp">
          ${rid ? `<a class="btn btn-sm" href="/api/runs/${rid}/report?fmt=html" target="_blank">查看报告</a>
          <a class="btn btn-sm" href="/api/runs/${rid}/report?fmt=xlsx">下载 Excel</a>` : ''}
        </div>
      </div>
      <div class="run-context">最近记录 R${String(rid).padStart(6, '0')} · ${esc((r.finished_at || r.started_at || '').slice(0,19).replace('T',' '))} · ${offline ? '事务状态不适用' : r.rolled_back ? '已回滚' : '未回滚或状态未确认'} · 验证覆盖 ${verified}/${r.total}（${pct(verified,total)}%）</div>
      ${r.skipped || verified < r.total ? '<div class="notice warn">存在未验证用例，本次不构成完整验收。请查看跳过原因并补齐结果。</div>' : ''}
      <div class="stats">
        <div class="stat"><div class="v">${r.total}</div><div class="k">总数</div></div>
        <div class="stat pass"><div class="v">${r.passed}</div><div class="k">通过</div></div>
        <div class="stat fail"><div class="v">${r.failed}</div><div class="k">失败</div></div>
        <div class="stat"><div class="v">${r.errored}</div><div class="k">异常</div></div>
        <div class="stat"><div class="v">${r.skipped}</div><div class="k">跳过</div></div>
        <div class="stat"><div class="v">${pct(r.passed, total)}%</div><div class="k">通过率</div></div>
      </div>
      <div class="filter-bar"><label for="runFilter">结果明细</label>
        <select id="runFilter"><option value="">全部（异常优先）</option><option value="error">异常</option><option value="fail">失败</option><option value="skip">跳过</option><option value="pass">通过</option></select>
        <span id="runCount" class="filter-count" aria-live="polite"></span></div>
      <div class="tablewrap"><table><thead><tr>
        <th style="width:70px">结果</th><th style="width:66px">编号</th><th>用例</th>
        <th style="width:78px">实际</th><th style="width:78px">期望</th>
        <th style="width:78px">差额</th><th style="width:96px">容差</th>
        <th>说明</th><th style="width:60px">耗时</th>
      </tr></thead><tbody>
      ${rows.map((x) => `<tr>
        <td><span class="tag ${x.verdict === 'pass' ? 'pass' : x.verdict === 'fail' ? 'fail' : 'warn'}">
          ${x.verdict === 'pass' ? 'PASS' : x.verdict === 'fail' ? 'FAIL' : x.verdict === 'error' ? 'ERROR' : 'SKIP'}
        </span></td>
        <td class="mono nowrap">${esc(x.case_code)}</td>
        <td>${esc(x.title)}</td>
        <td class="mono nowrap">${esc(x.actual || '—')}</td>
        <td class="mono nowrap">${esc(x.expected || '—')}</td>
        <td class="mono nowrap" style="color:${x.diff && Number(x.diff) !== 0 ? 'var(--fail)' : 'inherit'}">${esc(x.diff || '—')}</td>
        <td class="muted nowrap">${esc(x.tolerance_desc || '')}</td>
        <td class="muted small">${execMsgHTML(x, r)}</td>
        <td class="mono nowrap">${x.elapsed_ms}ms</td>
      </tr>`).join('')}
      </tbody></table></div>
    </div>
    <details class="card"><summary class="card-hd">执行日志</summary>
      <div class="card-bd"><div class="log">${colorLog(r.log)}</div></div>
    </details>`;
  $('execBody').innerHTML = html;
  const filter = $('runFilter');
  filter.onchange = () => {
    let n = 0;
    $('execBody').querySelectorAll('tbody tr').forEach((tr, i) => {
      tr.hidden = !!filter.value && rows[i].verdict !== filter.value;
      if (!tr.hidden) n++;
    });
    $('runCount').textContent = `显示 ${n} / ${rows.length} 条`;
  };
  filter.onchange();
}

/* ERROR 行补一句人话：驱动抛的 syntax error 原文看不出"是方言不匹配"，
   用户会以为用例写错了。提示只加在异常行，原文保留可追溯。 */
function execMsgHTML(x, r) {
  const raw = x.message || '';
  if (x.verdict !== 'error' || !raw) return esc(raw);
  const syntax = /syntax error|no such function|no such column|no such table|wrong number of arguments|ORA-009|SQL syntax/i.test(raw);
  if (!syntax) return esc(raw);
  const hint = r.is_demo
    ? '可能原因：执行库是 SQLite 演示库，不支持生成方言的该语法；可把项目方言切到 SQLite 重新生成，或改连真实库'
    : '可能原因：目标库不存在该语法或对象；核对项目方言与执行库是否一致';
  return `<div style="color:#b45309;margin-bottom:2px">${esc(hint)}</div>${esc(raw)}`;
}

function colorLog(text) {
  return esc(text || '').split('\n').map((line) => {
    if (line.startsWith('[PASS]')) return `<span class="p">${line}</span>`;
    if (line.startsWith('[FAIL]')) return `<span class="f">${line}</span>`;
    if (line.startsWith('[ERROR]')) return `<span class="e">${line}</span>`;
    return line;
  }).join('\n');
}

/* ---------------------------------------------------------------- 文档上传（多文件）
   真实材料从来不止一个文件：指标需求表、数据字典、已有 .sql 脚本，分三四个。
   原来每次上传都会替换上一次的结果，等于只能导一个。
   现在改成队列：多次拖入会累积，最后一次性合并填入。 */
let ingestQueue = [];   // [{ file, data?, error? }]

async function uploadDocs(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  const box = $('ingestResult');
  $('dropzone').classList.remove('drag');

  box.innerHTML = `<div class="ingest-box"><div class="q-total">
    <span class="busy"><span class="spin"></span>
    正在解析 ${files.length} 份文档…</span></div></div>`;

  const epoch = projectEpoch;
  for (const f of files) {
    await uploadOne(f, ingestQueue);
    if (epoch !== projectEpoch) return;
  }
  renderQueue();
}

async function uploadOne(file, queue) {
  const fd = new FormData();
  fd.append('file', file);
  try {
    // 不能手写 Content-Type，必须让浏览器带上 multipart 的 boundary
    const r = await fetch('/api/ingest', { method: 'POST', body: fd });
    const data = await r.json().catch(() => null);
    if (!r.ok || !data || !data.ok) {
      const msg = (data && (data.message || data.detail)) || `解析失败（HTTP ${r.status}）`;
      queue.push({ file, error: msg });
      return;
    }
    queue.push({ file, data });
  } catch (e) {
    queue.push({ file, error: e.message });
  }
}

function renderQueue() {
  const box = $('ingestResult');
  if (!ingestQueue.length) { box.innerHTML = ''; syncTopPipe(); return; }

  const okItems = ingestQueue.filter((x) => x.data);
  const badCount = ingestQueue.length - okItems.length;
  const totalTables = okItems.reduce((n, x) => n + (x.data.tables || []).length, 0);

  const items = ingestQueue.map((it, i) => {
    if (it.error) {
      return `<div class="q-item err">
        <div class="q-hd"><span class="q-nm">${esc(it.file.name)}</span>
          <button class="q-x" data-i="${i}">×</button></div>
        <div class="q-sum">⚠ ${esc(it.error)}</div>
      </div>`;
    }
    const d = it.data;
    const tb = (d.tables || []).length;
    const rl = (d.req_text || '').length;
    return `<div class="q-item">
      <div class="q-hd"><span class="q-nm">${esc(d.filename)}</span>
        <button class="q-x" data-i="${i}">×</button></div>
      <div class="q-sum">${esc(d.summary)}${rl ? `　·　需求正文 ${rl} 字` : ''}${
        tb ? `　·　${tb} 张表` : ''}</div>
    </div>`;
  }).join('');

  box.innerHTML = `<div class="ingest-box">
    <div class="q-total ${badCount ? 'warn' : ''}">
      <b>已解析 ${okItems.length} 份${badCount ? `（${badCount} 份失败）` : ''}</b>
      合计 ${totalTables} 张表、需求正文 ${okItems.reduce((n, x) => n + (x.data.req_text || '').length, 0)} 字
    </div>
    ${items}
    <div class="ingest-actions">
      <button class="btn btn-primary btn-sm" id="btnAutoImport"
        ${okItems.length ? '' : 'disabled'}>导入并生成</button>
      <button class="btn btn-sm" id="btnApplyQueue"
        ${okItems.length ? '' : 'disabled'}>只填表单不生成</button>
      <button class="btn btn-sm" id="btnClearQueue">清空队列</button>
    </div>
    <div id="autoStatus" class="muted small" style="margin-top:8px;line-height:1.7"></div>
  </div>`;

  box.querySelectorAll('.q-x').forEach((btn) => {
    btn.onclick = () => {
      ingestQueue.splice(parseInt(btn.dataset.i, 10), 1);
      renderQueue();
    };
  });
  $('btnClearQueue').onclick = () => { ingestQueue = []; renderQueue(); };
  $('btnApplyQueue').onclick = applyQueue;
  $('btnAutoImport').onclick = importAndGenerate;
  syncTopPipe();
}

/* 一键：解析 → 建项目 → 生成功能点/用例/SQL。
   用户手里就是几个文件，中间那些"填表单""点生成"对确认没帮助，
   只是把手动步骤塞进自动流程里。 */
async function importAndGenerate() {
  const okItems = ingestQueue.filter((x) => x.data);
  if (!okItems.length || S.running) return;
  const epoch = projectEpoch;
  if ((S.cur || ['inName','inReq','inDdl','inRules'].some(id => $(id).value.trim())) && !await askConfirm({
    title: '使用上传的文件新建项目？', text: '仅使用队列中的文件，不包含表单中手工填写的内容。要采用编辑后的表单，请改用「保存并生成功能点」。', okText: '用文件新建' })) return;
  if (epoch !== projectEpoch) return;

  const btn = $('btnAutoImport');
  const status = $('autoStatus');
  S.running = true;
  syncTopPipe();
  busy(btn, true, '处理中');

  try {
    status.innerHTML = '① 正在解析文档、合并需求与表结构…';
    const fd = new FormData();
    okItems.forEach((x) => fd.append('files', x.file, x.file.name));
    fd.append('is_rehearsal', $('inRehearsal').checked ? 'true' : 'false');
    const r = await fetch('/api/ingest/project', { method: 'POST', body: fd });
    const d = await r.json().catch(() => null);
    if (!r.ok || !d || !d.ok) {
      throw new Error((d && (d.message || d.detail)) || `建项目失败（HTTP ${r.status}）`);
    }

    const modelTip = d.model_name ? `，模型：${esc(d.model_name)}` : '，未选模型';
    status.innerHTML = `② 已建项目「${esc(d.name)}」，${d.table_count} 张表${modelTip}，正在拆功能点…`;

    await refreshProjectCards();
    if (epoch === projectEpoch) await openProject(d.project_id, true);
    // 即使用户已离开，仍只为本次创建的项目启动任务。
    await launchGenerate(d.project_id, 'all');

    // 队列清空后 autoStatus 节点已被 renderQueue 销毁，③ 只能走 toast
    toast(`已建项目「${d.name}」，生成已转后台；进度在左侧任务列表查看，可继续添加项目并发执行`, 'ok');
    refreshTasks();

    if (d.conflicts && d.conflicts.length) {
      setTimeout(() => toast(`注意：有 ${d.conflicts.length} 处表结构冲突，见解析提示`, 'err'), 1200);
    }
  } catch (e) {
    status.innerHTML = `<span style="color:var(--fail)">失败：${esc(e.message)}</span>`;
    toast(e.message, 'err');
  } finally {
    S.running = false;
    syncTopPipe();
    busy(btn, false);
  }
}

async function applyQueue() {
  const okItems = ingestQueue.filter((x) => x.data);
  if (!okItems.length) return;

  const hasContent = ($('inReq').value.trim() || $('inDdl').value.trim());
  if (hasContent) {
    const ok = await askConfirm({
      title: '覆盖表单内容',
      text: '表单里已有内容，填入会覆盖。\n\n已解析的文档还在队列里，随时可以再次填入。',
      okText: '覆盖',
    });
    if (!ok) return;
  }

  const btn = $('btnApplyQueue');
  busy(btn, true, '合并中');

  let payload = null;
  try {
    if (okItems.length === 1) {
      // 单份直接用解析结果，没必要再跑一次合并
      payload = okItems[0].data;
    } else {
      const fd = new FormData();
      okItems.forEach((x) => fd.append('files', x.file, x.file.name));
      const r = await fetch('/api/ingest/merge', { method: 'POST', body: fd });
      const d = await r.json().catch(() => null);
      if (!r.ok || !d || !d.ok) {
        toast((d && (d.message || d.detail)) || `合并失败（HTTP ${r.status}）`, 'err');
        return;
      }
      payload = d;
    }

    if (payload.req_text) $('inReq').value = payload.req_text;
    if (payload.ddl_text) $('inDdl').value = payload.ddl_text;
    if (!$('inName').value.trim()) {
      const base = okItems[0].data.filename.replace(/\.[^.]+$/, '').slice(0, 40);
      $('inName').value = okItems.length > 1
        ? `${base} 等 ${okItems.length} 份` : (base || '未命名需求');
    }
    previewDdl();

    const conflicts = payload.conflicts || [];
    if (conflicts.length) {
      toast(`已填入，但有 ${conflicts.length} 处表结构冲突需要核对`, 'err');
      $('ingestResult').insertAdjacentHTML('afterbegin', `<div class="notice warn" style="margin-bottom:10px">
        <b>表结构冲突</b><br>${conflicts.map(esc).join('<br>')}</div>`);
    } else {
      toast(`已合并填入 ${okItems.length} 份文档，请核对字段后再生成`, 'ok');
    }
    document.querySelector('.grid2')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  } catch (e) {
    toast(e.message, 'err');
  } finally {
    busy(btn, false);
  }
}

/* 数据字典模板：拿不到 DDL 时，用这份 Excel 向对方要。
   有表结构时给"预填版"，字段名不用重敲 —— 敲错一个字母，后面生成的 SQL 全错还不报错 */
if ($('btnDictTpl')) {
  $('btnDictTpl').onclick = async () => {
    const hasDdl = S.cur && S.cur.ddl_parsed && (S.cur.ddl_parsed.table_count || 0) > 0;
    if (!hasDdl) {
      window.location.href = '/api/dict-template';
      return;
    }
    const prefilled = await askConfirm({
      title: '下载哪种模板',
      text: '当前项目已解析出表结构，两种模板：\n\n'
          + '预填版 —— 已列出的字段不用重敲，只补「值域」和「关联」两列\n'
          + '空白版 —— 发给对方从头填，带填写说明和示例',
      okText: '预填版',
      cancelText: '空白版',
    });
    if (prefilled === null) return;   // 关掉弹窗 = 什么都不下载
    window.location.href = prefilled
      ? `/api/projects/${S.cur.id}/dict-template`
      : '/api/dict-template';
  };
}

(function bindUpload() {
  const dz = $('dropzone');
  const input = $('fileInput');
  if (!dz) return;
  dz.onclick = () => input.click();
  dz.onkeydown = (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); }
  };
  input.onchange = () => { uploadDocs(input.files); input.value = ''; };
  ['dragenter', 'dragover'].forEach((ev) => dz.addEventListener(ev, (e) => {
    e.preventDefault(); dz.classList.add('drag');
  }));
  ['dragleave', 'drop'].forEach((ev) => dz.addEventListener(ev, (e) => {
    e.preventDefault(); dz.classList.remove('drag');
  }));
  dz.addEventListener('drop', (e) => {
    const fs = e.dataTransfer?.files;
    if (fs && fs.length) uploadDocs(fs);
  });
})();

/* ---------------------------------------------------------------- 数据库连接配置 */
function openDbCfg() {
  if (!S.cur) { toast('请先选择项目', 'err'); return; }
  const conn = S.cur.db_conn || {};
  $('dbType').value = conn.type || 'oracle';
  $('dbHost').value = conn.host || '';
  $('dbPort').value = conn.port || '';
  $('dbName').value = conn.dbname || '';
  $('dbUser').value = conn.user || '';
  $('dbPass').value = '';
  $('dbPass').placeholder = S.cur.db_password_set ? '已保存，留空不修改' : '未设置';
  $('dbEncState').textContent = S.meta?.llm?.key_encryption ? 'AES 加密' : '当前环境未加密';
  $('dbTestOut').innerHTML = '';
  previewDsn();
  $('dbModal').classList.add('show');
  $('dbHost').focus();
}
function closeDbCfg() { $('dbModal').classList.remove('show'); }

function previewDsn() {
  const t = $('dbType').value, host = $('dbHost').value.trim();
  const port = $('dbPort').value.trim(), name = $('dbName').value.trim();
  const user = $('dbUser').value.trim();
  if (!host) { $('dbPreview').textContent = ''; return; }
  const auth = user ? `${user}:***@` : '';
  const p = port || ({ oracle: 1521, mysql: 3306, postgresql: 5432, dm: 5236, hive: 10000 }[t] || '');
  const tail = (t === 'oracle') ? `/?service_name=${name}` : `/${name}`;
  $('dbPreview').textContent = `预览：${t}://${auth}${host}:${p}${tail}`;
}

$('dbType').onchange = () => {
  const d = { oracle: 1521, mysql: 3306, postgresql: 5432, dm: 5236, hive: 10000 };
  if (d[$('dbType').value]) $('dbPort').value = d[$('dbType').value];
  previewDsn();
};
['dbHost', 'dbPort', 'dbName', 'dbUser'].forEach((id) => {
  const el = $(id); if (el) el.oninput = previewDsn;
});

$('btnDbCfg').onclick = openDbCfg;
$('btnDbClose').onclick = closeDbCfg;
$('dbModal').onclick = (e) => { if (e.target === $('dbModal')) closeDbCfg(); };

function dbPayload() {
  const raw = $('dbPass').value;
  const body = {
    type: $('dbType').value,
    host: $('dbHost').value.trim(),
    port: $('dbPort').value.trim() ? parseInt($('dbPort').value, 10) : null,
    dbname: $('dbName').value.trim(),
    user: $('dbUser').value.trim(),
  };
  if (raw) body.password = raw;
  return body;
}

$('btnDbSave').onclick = async (e) => {
  if (!S.cur) return;
  const body = dbPayload();
  if (!body.host) { toast('请填写主机地址', 'err'); return; }
  const btn = e.currentTarget;
  busy(btn, true, '保存中');
  try {
    const before = S.cur.dialect;
    const r = await api(`/projects/${S.cur.id}/dbconn`, { method: 'PUT', body: JSON.stringify(body) });
    await openProject(S.cur.id);
    closeDbCfg();
    if (r.dialect_changed) {
      toast(`目标库已改为 ${r.dialect_label}，已生成的 SQL 是旧方言语法，请重新生成`, 'err');
      return;
    }
    toast(r.missing && r.missing.length
      ? `已保存，但还缺：${r.missing.join('、')}`
      : '连接配置已保存，需重新执行才生效', r.missing && r.missing.length ? 'err' : 'ok');
  } catch (err) {
    toast(err.message, 'err');
  } finally { busy(btn, false); }
};

$('btnDbTest').onclick = async (e) => {
  if (!S.cur) return;
  const btn = e.currentTarget;
  busy(btn, true, '连接中');
  $('dbTestOut').innerHTML = '';
  try {
    const r = await api(`/projects/${S.cur.id}/dbconn/test`, {
      method: 'POST', body: JSON.stringify(dbPayload()),
    });
    $('dbTestOut').innerHTML = r.ok
      ? `<div class="notice" style="border-left-color:var(--pass);background:var(--pass-soft)">
           <b>连接成功</b><br>${esc(r.message || '')}</div>`
      : `<div class="notice warn"><b>连不上</b><br>${esc(r.message || '')}</div>`;
  } catch (err) {
    $('dbTestOut').innerHTML = `<div class="notice warn"><b>连不上</b><br>${esc(err.message)}</div>`;
  } finally { busy(btn, false); }
};

/* ---------------------------------------------------------------- 离线回填 */
async function uploadBackfill(file) {
  if (!S.cur || !file || $('btnPickBackfill').disabled) return;
  const epoch = projectEpoch, pid = S.cur.id, seq = ++resultSeq;
  $('btnPickBackfill').disabled = true;
  $('execBody').replaceChildren();
  const box = $('backfillBody');
  box.innerHTML = `<div class="notice"><span class="busy"><span class="spin"></span>
    正在解析 ${esc(file.name)}…</span></div>`;

  const fd = new FormData();
  fd.append('file', file);
  try {
    const r = await fetch(`/api/projects/${pid}/backfill`, { method: 'POST', body: fd });
    const d = await r.json().catch(() => null);
    if (seq !== resultSeq || epoch !== projectEpoch) return;
    if (!r.ok || !d || !d.ok) {
      const msg = (d && (d.message || d.detail)) || `回填失败（HTTP ${r.status}）`;
      box.innerHTML = `<div class="notice warn"><b>回填未成功</b><br>${esc(msg)}</div>`;
      return;
    }
    // 连库和离线复用同一张结果卡，避免同一页面出现两份相互矛盾的结论。
    box.innerHTML = d.unmatched?.length ? `<div class="notice warn">${d.unmatched.length} 条编号未匹配或重复：${d.unmatched.slice(0,10).map(esc).join('、')}。请核对交付包。</div>` : '';
    const verdict = runVerdict(d);
    toast(`回填完成：${verdict.label} · ${d.passed}/${d.total} 通过`, verdict.cls === 'pass' ? 'ok' : 'err');
    await showLatestRun(pid, d.run_id);
    await refreshProjectCards().catch(() => toast('回填已保存，项目列表刷新失败', 'err'));
  } catch (e) {
    if (epoch === projectEpoch && seq === resultSeq) box.innerHTML = `<div class="notice warn"><b>回填失败</b><br>${esc(e.message)}</div>`;
  } finally {
    if (epoch === projectEpoch) $('btnPickBackfill').disabled = false;
  }
}

$('btnPickBackfill').onclick = () => $('backfillFile').click();
$('backfillFile').onchange = () => {
  const f = $('backfillFile').files[0];
  if (f) uploadBackfill(f);
  $('backfillFile').value = '';
};

document.querySelectorAll('[data-exec-mode]').forEach((btn) => {
  btn.onclick = () => {
    const mode = btn.dataset.execMode;
    document.querySelectorAll('[data-exec-mode]').forEach((b) => {
      const on = b.dataset.execMode === mode;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    if ($('execPaneOnline')) $('execPaneOnline').hidden = mode !== 'online';
    if ($('execPaneOffline')) $('execPaneOffline').hidden = mode !== 'offline';
    if ($('execModeHint')) {
      $('execModeHint').textContent = mode === 'online'
        ? '事务内执行并强制回滚，不留痕迹'
        : '外网无库连接时，上传内网填好的结果 CSV 自动判定';
    }
  };
});

/* ---------------------------------------------------------------- 标签页 */
function switchTab(name) {
  const panels = document.querySelector('.panels');
  const prev = document.querySelector('.tabs button.active')?.dataset.tab;
  if (panels && prev && prev !== name && S.cur) {
    S.scrollPositions = S.scrollPositions || {};
    S.scrollPositions[prev] = panels.scrollTop;
  }
  document.querySelectorAll('.tabs button').forEach((b) => {
    const on = b.dataset.tab === name;
    b.classList.toggle('active', on);
    b.setAttribute('aria-selected', on ? 'true' : 'false');
    b.tabIndex = on ? 0 : -1;
  });
  document.querySelectorAll('.panel').forEach((p) => {
    p.classList.toggle('active', p.id === 'panel-' + name);
  });
  // 每个阶段独立滚动位置：从用例表底部切到 SQL 不再继承上一页的滚动偏移
  if (panels) {
    const keep = (prev && prev !== name && S.cur) ? (S.scrollPositions?.[name] || 0) : 0;
    panels.scrollTop = keep;
  }
  if ((name === 'points' || name === 'cases') && S.cur) {
    loadAudit().then(() => {
      if (!S.cur) return;
      if (name === 'points') renderPoints();
      else if (document.activeElement !== $('cfQ')) renderCases();
    });
  }
  if (name === 'rules' && !S.rulesLoaded) loadRules();
  if (name === 'stddict') loadStdDictFields();
  syncNavActive();
}

/* ---------------------------------------------------------------- 绑定 */
const tabButtons = Array.from(document.querySelectorAll('.tabs button'));
tabButtons.forEach((b, i) => {
  b.tabIndex = b.classList.contains('active') ? 0 : -1;
  b.onclick = () => switchTab(b.dataset.tab);
  // WAI-ARIA tabs：左右方向键切页、Home/End 到首尾，焦点随选中项移动
  b.onkeydown = (e) => {
    let next = null;
    if (e.key === 'ArrowRight') next = (i + 1) % tabButtons.length;
    else if (e.key === 'ArrowLeft') next = (i - 1 + tabButtons.length) % tabButtons.length;
    else if (e.key === 'Home') next = 0;
    else if (e.key === 'End') next = tabButtons.length - 1;
    if (next === null) return;
    e.preventDefault();
    const target = tabButtons[next];
    switchTab(target.dataset.tab);
    target.focus();
  };
});

/* 首页三入口：平台任务 / 上传文档 / 手工新建 */
$('sgPull').onclick = () => $('navPull').click();
$('sgUpload').onclick = () => $('dropzone').click();
$('sgNew').onclick = () => $('btnNew').click();

/* 窄屏（≤600px）项目栏改抽屉：开关按钮/遮罩/Esc/选中项目都会收起 */
function setDrawer(open) {
  $('projectSidebar').classList.toggle('open', open);
  $('sbScrim').hidden = !open;
  $('btnSbToggle').setAttribute('aria-expanded', open ? 'true' : 'false');
}
$('btnSbToggle').onclick = () => setDrawer(!$('projectSidebar').classList.contains('open'));
$('sbScrim').onclick = () => setDrawer(false);

/* Esc 关闭配置弹窗（确认框/编辑框有自己的 Esc 语义，且可能叠在配置弹窗上，
   它们开着时这里不插手，保证只关最上面那层） */
document.addEventListener('keydown', (e) => {
  if (e.key !== 'Escape') return;
  if ($('cfModal').classList.contains('show') || $('editModal').classList.contains('show')) return;
  if ($('dbModal').classList.contains('show')) closeDbCfg();
  else if ($('qdbModal').classList.contains('show')) closeQCfg();
  else if ($('llmModal').classList.contains('show')) closeLlm();
  else if ($('batchModal').classList.contains('show')) closeBatch();
  else if ($('projectSidebar').classList.contains('open')) setDrawer(false);
  else if (!$('platformGroup').hidden) hidePlatformGroup();
});

/* 功能点/SQL 卡片头是 div+onclick，键盘用户够不着；
   补 tabindex 后用委托统一支持 Enter/Space 展开 */
document.addEventListener('keydown', (e) => {
  if ((e.key === 'Enter' || e.key === ' ') && e.target.classList?.contains('fp-hd')) {
    e.preventDefault();
    e.target.click();
  }
});

$('btnNew').onclick = async () => {
  // 手工添加会清空来源表单：编辑中的修改先确认，不能被静默丢掉
  if (hasUnsaved() || ingestQueue.length) {
    const ok = await askConfirm({
      title: '有未保存的修改',
      text: '新建项目会清空当前表单和上传队列，是否继续？',
      okText: '丢弃并新建', danger: true,
    });
    if (!ok) return;
  }
  S.cur = null;
  S.editingSource = false;
  S.reqExpanded = false;
  ingestQueue = [];
  renderQueue();
  setDrawer(false);
  renderEmpty();
  renderProjectList();
  $('inName').value = '';
  $('inRehearsal').checked = false;
  $('inReq').value = '';
  $('inDdl').value = '';
  $('inRules').value = '';
  $('ddlPreview').textContent = '';
  $('btnSave').dataset.old = '';
  $('btnSave').innerHTML = '保存并生成功能点';
  switchTab('input');
  $('inName').focus();
};

$('btnEditSource').onclick = () => { if (!guardGen()) showSourceEditor(true); };
$('btnCancelSource').onclick = async () => {
  const p = S.cur;
  // 收起时若表单和已保存内容不一致，提示会丢弃 —— 静默丢掉用户改了一半的口径最气人
  if (hasUnsaved()) {
    const ok = await askConfirm({
      title: '放弃修改',
      text: '来源表单有未保存的修改，收起后会丢失。',
      okText: '放弃修改',
      danger: true,
    });
    if (!ok) return;
    $('inName').value = p.name;
    $('inRehearsal').checked = !!p.is_rehearsal;
    $('inReq').value = p.req_text || '';
    $('inDdl').value = p.ddl_text || '';
    $('inRules').value = p.rule_notes || '';
  }
  showSourceEditor(false);
};
$('srcReqMore').onclick = () => {
  S.reqExpanded = !S.reqExpanded;
  renderInputSummary();
};

$('btnDemoReq').onclick = async () => {
  try {
    const epoch = projectEpoch;
    const d = await api('/demo');
    if (epoch !== projectEpoch || ($('inReq').value.trim() && !await askConfirm({title:'覆盖需求原文？', text:'当前内容将被示例需求替换。', okText:'替换', danger:true}))) return;
    $('inReq').value = d.requirement;
    if (!$('inName').value.trim()) $('inName').value = '对公存款客户级汇总加工';
    syncTopPipe();
    toast('示例需求已填入', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

$('btnDemoDdl').onclick = async () => {
  try {
    const epoch = projectEpoch;
    const d = await api('/demo');
    if (epoch !== projectEpoch || ($('inDdl').value.trim() && !await askConfirm({title:'覆盖表结构？', text:'当前建表语句将被示例 DDL 替换。', okText:'替换', danger:true}))) return;
    $('inDdl').value = d.ddl;
    previewDdl();
    toast('示例 DDL 已填入（3 张表：ODS→DWD）', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

function previewDdl() {
  syncTopPipe();
  clearTimeout(S.ddlTimer);
  S.ddlTimer = setTimeout(async () => {
    const text = $('inDdl').value;
    if (!text.trim()) { $('ddlPreview').textContent = ''; return; }
    try {
      const r = await api('/ddl/parse', { method: 'POST', body: JSON.stringify({ ddl_text: text }) });
      $('ddlPreview').innerHTML = `<span class="tag ${r.tables.length ? 'pass' : 'warn'}">${
        r.tables.length ? '已识别' : '未识别'}</span> ${esc(r.summary)}`;
    } catch (e) { $('ddlPreview').textContent = ''; }
  }, 420);
}
$('inDdl').oninput = previewDdl;

$('inputEditor').addEventListener('input', syncTopPipe);
$('btnSave').onclick = () => saveProject(true);

$('btnDel').onclick = async () => {
  if (!S.cur) return;
  const ok = await askConfirm({
    title: '归档项目',
    text: `「${S.cur.name}」\n\n它的 ${S.cur.stats.points} 个功能点、${S.cur.stats.cases} 条用例和对应 SQL 会从列表移入归档。\n\n执行记录与报告会保留，可在库中追溯。`,
    okText: '归档',
    danger: true,
  });
  if (!ok) return;
  try {
    await api(`/projects/${S.cur.id}`, { method: 'DELETE' });
    S.cur = null;
    await loadProjects();
    toast('已归档', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

$('btnRePoints').onclick = async () => {
  const ok = await askConfirm({
    title: '重新拆分',
    text: `将覆盖 ${S.cur.stats.points} 个功能点、${S.cur.stats.cases} 条用例和 ${S.cur.stats.sql} 份 SQL，含人工修改，无法撤销。`,
    okText: '继续',
    danger: true,
  });
  if (!ok) return;
  genStep('points');
};
$('btnGenCases').onclick = () => genStep('cases');
$('btnReCases').onclick = () => genStep('cases');
$('btnGenSql').onclick = () => genStep('sql');
$('cfQ').addEventListener('input', () => {
  S.caseFilter.q = $('cfQ').value;
  renderCases();
});
$('cfFp').onchange = () => {
  S.caseFilter.fp = $('cfFp').value;
  renderCases();
};
$('cfDim').onchange = () => {
  S.caseFilter.dim = $('cfDim').value;
  renderCases();
};
$('cfReset').onclick = () => {
  S.caseFilter = { q: '', fp: '', dim: '' };
  renderCases();
};
$('btnReSql').onclick = () => genStep('sql');
$('btnPipe').onclick = async () => {
  if (S.running) return;
  if (!S.cur) return hasParsedQueue() ? importAndGenerate() : saveProject(true);
  if (hasUnsaved()) return saveProject(true, 'all');
  const live = liveTaskFor(S.cur.id);
  if (live) { toast(liveBusyTip(live), ''); return; }
  const ok = await askConfirm({
    title: '一键生成',
    danger: !!S.cur.stats.points,
    text: `将重新生成，覆盖 ${S.cur.stats.points} 个功能点、${S.cur.stats.cases} 条用例和 ${S.cur.stats.sql} 份 SQL，含人工修改。\n\n`
      + '任务在后台跑，进度在左侧任务列表看，期间可以继续操作其他任务。'
      + (hasTargetDb(S.cur) ? '\n完成后若已配置目标库，会自动发起执行核查。' : ''),
    okText: '开始生成',
  });
  if (!ok) return;
  const btn = $('btnPipe');
  busy(btn, true, '发起中');
  try {
    await launchGenerate(S.cur.id, 'all');
  } catch (e) { toast(e.message, 'err'); }
  finally { busy(btn, false); syncTopPipe(); }
};
$('btnSaveTol').onclick = async () => {
  if (!S.cur) return;
  const type = $('selTolType').value;
  const raw = $('inTolValue').value.trim();
  const val = type === 'exact' ? 0 : parseFloat(raw);
  if (type !== 'exact' && (isNaN(val) || val < 0)) { toast('容差值需为非负数', 'err'); return; }
  if (type === 'rel' && val >= 1) { toast('相对误差应小于 1（0.001 表示 0.1%）', 'err'); return; }
  const okTol = await askConfirm({
    title: '应用默认容差',
    text: '应用后需要重新生成用例，容差才会写入每条用例。',
    okText: '继续',
  });
  if (!okTol) return;
  try {
    await api(`/projects/${S.cur.id}`, {
      method: 'PATCH',
      body: JSON.stringify({ default_tol_type: type, default_tol_value: val }),
    });
    await openProject(S.cur.id);
    toast('默认容差已更新，请到「功能点」页重新生成用例', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};
$('btnRun').onclick = runExec;

/* 目标库提示：DSN 留空会静默走演示库，这件事必须写在界面上，
   否则用户会拿着一份"演示库的 19/19 通过"当成自己业务库的结论。 */
function updateDbTarget() {
  const box = $('dbTarget');
  if (!box) return;
  const dsn = $('inDsn') ? $('inDsn').value.trim() : '';
  const conn = (S.cur && S.cur.db_conn) || {};
  const saved = !!(conn.host && conn.host.trim());
  if (!dsn && saved) {
    box.innerHTML = `<div class="t real">
      <span>✓</span>
      <span><b>当前目标：已保存的连接配置</b><br>
      <span class="mono">${esc(S.cur.db_conn_desc || '')}</span><br>
      执行在事务内进行，跑完默认<b>整体回滚</b>，不留痕迹。</span>
    </div>`;
    return;
  }
  if (!dsn) {
    box.innerHTML = `<div class="t demo">
      <span>⚠</span>
      <span><b>当前目标：内置演示库</b>（SQLite，3 条客户 / 6 条账户的示例数据）<br>
      这不是你的业务库。要验证真实数据，请在上面填连接串。</span>
    </div>`;
    return;
  }
  const masked = dsn.replace(/:\/\/([^:]+):([^@]+)@/, '://$1:***@');
  const isSqlite = dsn.startsWith('sqlite');
  box.innerHTML = `<div class="t ${isSqlite ? 'demo' : 'real'}">
    <span>${isSqlite ? '⚠' : '✓'}</span>
    <span><b>当前目标：${isSqlite ? 'SQLite 文件' : '外部数据库'}</b><br>
    <span class="mono">${esc(masked)}</span><br>
    执行在事务内进行，跑完默认<b>整体回滚</b>，不留痕迹。</span>
  </div>`;
}
$('inDsn').oninput = updateDbTarget;

$('btnResetDemo').onclick = async () => {
  const okReset = await askConfirm({
    title: '重置内置演示表',
    text: '只清空重建 ODS_CUST / ODS_ACCT / DWD_CUST_ACCT_SUM 三张内置表，恢复初始种子数据。\n演示库里的其他表（演练假表、你自建的表）不受影响。',
    okText: '重置',
    danger: true,
  });
  if (!okReset) return;
  try {
    const r = await fetch('/api/demo/reset', { method: 'POST' });
    if (!r.ok) throw new Error('重置失败');
    toast('内置演示表已重置（其他表未动）', 'ok');
    $('execBody').innerHTML = '';
  } catch (e) { toast(e.message, 'err'); }
};


/* ---------------------------------------------------------------- 模型库
   模型是可复用的基础设施，存在库里、各项目共用。
   项目只记一个 model_profile_id，新建项目时自动继承"默认模型"。 */
let modelCache = [];
let editingModelId = null;
let modelFormOpen = false;

function openLlm() {
  // 不再要求先有项目：模型是全局配置，什么时候配都该能配。
  // 没选项目时只是不能"挂载"，增删改测都不受影响
  $('llmEncState').textContent = S.meta?.llm?.key_encryption
    ? 'AES 加密' : '未装 cryptography：密钥拒绝保存';
  $('llmTestOut').innerHTML = '';
  $('modelForm').hidden = true;
  modelFormOpen = false;
  editingModelId = null;
  $('llmModal').classList.add('show');
  $('btnModelAdd').focus();
  loadModels();
}
function closeLlm() { $('llmModal').classList.remove('show'); }

async function loadModels() {
  try {
    modelCache = await api('/models');
    renderModels();
  } catch (e) {
    $('modelList').innerHTML = `<div class="notice warn">加载失败：${esc(e.message)}</div>`;
  }
}

function renderModels() {
  const cur = S.cur || {};
  const noProj = !S.cur;
  const hint = noProj
    ? `<div class="model-tip" style="margin:0 0 10px;padding:8px 10px;background:#fafbfc;
         border:1px solid var(--border);border-radius:6px">
         当前没有打开的分析项目。模型配置照常可以增删改测，
         <b>挂载</b>到项目需要先打开或添加一个项目。</div>`
    : '';
  if (!modelCache.length) {
    $('modelList').innerHTML = hint + `<div class="model-tip">
      还没有配置过模型。点下面「+ 新增模型」建一个，之后所有分析项目都能直接选，
      不用每次新建都重填地址和 Key。</div>`;
    return;
  }
  $('modelList').innerHTML = hint + modelCache.map((m) => {
    const active = cur.model_profile_id === m.id;
    const meta = m.mode === 'mock'
      ? '离线规则引擎 · 不调用模型'
      : `${esc(m.base_url || '未填地址')} · ${esc(m.model || '未填模型名')}`;
    const tags = [
      m.is_default ? '<span class="tag blue">默认</span>' : '',
      m.mode === 'mock' ? '<span class="tag gray">离线</span>' : '',
      m.api_key_set ? '' : (m.mode === 'mock' ? '' : '<span class="tag warn">无 Key</span>'),
    ].join('');
    return `<div class="model-item ${active ? 'active' : ''}">
      <div class="pick"><input type="radio" name="modelPick" value="${m.id}" ${active ? 'checked' : ''}></div>
      <div class="info">
        <div class="nm">${esc(m.name)}${tags}</div>
        <div class="meta">${meta}</div>
      </div>
      <div class="acts">
        <button class="btn" data-act="test" data-id="${m.id}">测试</button>
        <button class="btn" data-act="edit" data-id="${m.id}">编辑</button>
        <button class="btn" data-act="del" data-id="${m.id}">删除</button>
      </div>
    </div>`;
  }).join('');

  $('modelList').querySelectorAll('input[name=modelPick]').forEach((el) => {
    el.onchange = () => pickModel(parseInt(el.value, 10));
  });
  $('modelList').querySelectorAll('button[data-act]').forEach((btn) => {
    btn.onclick = () => {
      const id = parseInt(btn.dataset.id, 10);
      const act = btn.dataset.act;
      if (act === 'test') testModel(id, btn);
      else if (act === 'edit') showModelForm(modelCache.find((x) => x.id === id));
      else if (act === 'del') removeModel(id);
    };
  });
}

async function pickModel(id) {
  if (!S.cur) {
    toast('先打开或添加一个项目，才能把模型挂到这个项目上', 'err');
    renderModels();
    return;
  }
  try {
    await api(`/projects/${S.cur.id}`, {
      method: 'PATCH', body: JSON.stringify({ model_profile_id: id }),
    });
    const m = modelCache.find((x) => x.id === id);
    // 重拉项目详情而不是手动改字段 —— 顶栏按钮、左侧状态、面板都要同步，
    // 逐个手改必漏（第一版就漏了侧栏）
    await openProject(S.cur.id);
    renderModels();
    toast(`当前项目改用「${m ? m.name : id}」，需重新生成才生效`, 'ok');
  } catch (e) {
    toast(e.message, 'err');
    renderModels();
  }
}

function showModelForm(m) {
  modelFormOpen = true;
  editingModelId = m ? m.id : null;
  $('mfTitle').textContent = m ? `编辑「${m.name}」` : '新增模型';
  $('llmName').value = m ? m.name : '';
  $('llmEngine').value = m ? m.mode : 'openai_compat';
  $('llmBase').value = m ? m.base_url : '';
  $('llmModel').value = m ? m.model : '';
  $('llmKey').value = '';
  $('llmKey').placeholder = m && m.api_key_set
    ? `已保存 ${m.api_key_masked}，留空表示不修改` : 'sk-...';
  $('llmKeyHint').textContent = m && m.api_key_set
    ? '要替换就输入新的，要清除就填一个 "-"。' : '';
  $('llmDefault').checked = m ? !!m.is_default : !modelCache.length;
  toggleEngineFields();
  $('modelForm').hidden = false;
  $('llmName').focus();
}

function toggleEngineFields() {
  const mock = $('llmEngine').value === 'mock';
  ['fldBase', 'fldModel', 'fldKey'].forEach((id) => { $(id).hidden = mock; });
}

$('llmEngine').onchange = toggleEngineFields;
$('btnLlmClose').onclick = closeLlm;
$('llmModal').onclick = (e) => { if (e.target === $('llmModal')) closeLlm(); };
$('btnModelAdd').onclick = () => showModelForm(null);
$('btnModelCancel').onclick = () => {
  $('modelForm').hidden = true;
  modelFormOpen = false;
  editingModelId = null;
};

$('btnModelSave').onclick = async (e) => {
  const body = {
    name: $('llmName').value.trim(),
    mode: $('llmEngine').value,
    base_url: $('llmBase').value.trim(),
    model: $('llmModel').value.trim(),
    api_key: $('llmKey').value.trim(),
    is_default: $('llmDefault').checked,
  };
  if (!body.name) { toast('给这个配置起个名字，方便以后识别', 'err'); return; }
  if (body.mode === 'openai_compat' && !body.base_url) {
    toast('大模型模式必须填地址（Base URL）', 'err'); return;
  }
  const btn = e.currentTarget;
  busy(btn, true, '保存中');
  try {
    if (editingModelId) {
      await api(`/models/${editingModelId}`, { method: 'PATCH', body: JSON.stringify(body) });
    } else {
      await api('/models', { method: 'POST', body: JSON.stringify(body) });
    }
    $('modelForm').hidden = true;
    modelFormOpen = false;
    editingModelId = null;
    await loadModels();
    if (S.cur) await openProject(S.cur.id);
    toast('已保存到模型库，所有分析项目都能选它', 'ok');
  } catch (err) {
    toast(err.message, 'err');
  } finally {
    busy(btn, false);
  }
};

async function testModel(id, btn) {
  const out = $('llmTestOut');
  out.innerHTML = '';
  busy(btn, true, '连接中');
  try {
    const r = await api(`/models/${id}/test`, {
      method: 'POST', body: JSON.stringify({}),
    });
    out.innerHTML = r.ok
      ? `<div class="notice" style="border-left-color:var(--pass);background:var(--pass-soft)">
           <b>连接成功</b><br>${esc(r.message)}</div>`
      : `<div class="notice warn"><b>连不上</b><br>${esc(r.message)}</div>`;
  } catch (err) {
    out.innerHTML = `<div class="notice warn"><b>连不上</b><br>${esc(err.message)}</div>`;
  } finally {
    busy(btn, false);
  }
}

async function removeModel(id) {
  const m = modelCache.find((x) => x.id === id);
  const used = m && m.used_by_projects
    ? `\n\n有 ${m.used_by_projects} 个项目正在使用它，删除后这些项目需要重新选模型。`
    : '';
  const ok = await askConfirm({
    title: '删除模型配置',
    text: `确定删除「${m ? m.name : id}」？${used}`,
    okText: '删除',
    danger: true,
  });
  if (!ok) return;
  try {
    const r = await api(`/models/${id}`, { method: 'DELETE' });
    await loadModels();
    if (S.cur) await openProject(S.cur.id);
    toast(r.message || '已删除', 'ok');
  } catch (e) {
    toast(e.message, 'err');
  }
}

/* ---------------------------------------------------------------- 后台任务
   任务级并发：不同项目可同时生成/执行，同一项目的生成仍由后端锁串行。
   页面只做两件事：发起（202 即返回）+ 轮询展示，不在前端等长请求。 */
const TASK_STATUS = {
  queued: ['排队中', 'gray'], running: ['执行中', 'run'], done: ['完成', 'pass'],
  failed: ['失败', 'fail'], cancelled: ['已取消', 'gray'], interrupted: ['已中断', 'warn'],
};
const TASK_KIND = {
  'async-all': '一键生成', 'async-points': '拆功能点', 'async-cases': '生成用例',
  'async-sql': '生成 SQL', 'async-execute': '连库执行', 'query-verify': '查数验证',
  points: '拆功能点', cases: '生成用例', sql: '生成 SQL', pipeline: '一键生成', execute: '连库执行',
};
const taskSeen = {};
// 轮询连续失败计数：服务停了页面不能装作一切正常，连续 3 次失败挂离线条
let taskPollFails = 0;
let taskReqSeq = 0;

function setTaskOffline(off) {
  const bar = $('taskOffline');
  if (bar) bar.hidden = !off;
  // 导航脚注的健康点跟着轮询状态走：离线时一眼可见，不用展开提示条才知道
  const h = $('gnavHealth');
  if (h) {
    h.querySelector('.dot').classList.toggle('bad', off);
    h.querySelector('.gnav-health-text').textContent = off ? '服务已离线' : '服务正常';
    h.title = off ? '本地服务可能已停止或正在重启' : '服务正常';
  }
}

async function refreshTasks() {
  // 页面不可见时不轮询：后台标签的定时器本来就被浏览器节流，
  // 拉回来的也是旧进度；回到前台时 visibilitychange 会立即补一次
  if (document.hidden) return;
  // 代际号：慢响应后到时直接丢弃，否则旧进度会盖掉新进度（进度条回跳）
  const seq = ++taskReqSeq;
  let list;
  try {
    list = await api('/tasks?limit=50');
  } catch (e) {
    if (seq !== taskReqSeq) return;
    taskPollFails += 1;
    if (taskPollFails >= 3) setTaskOffline(true);
    return;
  }
  if (seq !== taskReqSeq) return;
  if (taskPollFails >= 3) setTaskOffline(false);
  taskPollFails = 0;
  S.tasks = list;
  // 任务从"排队/执行中"变成终态：提示 + 刷新当前项目 + 执行类自动出结果
  let refreshCur = false;
  const finished = [];
  list.forEach((t) => {
    const prev = taskSeen[t.id];
    if (prev && ['queued', 'running'].includes(prev)
        && ['done', 'failed', 'cancelled', 'interrupted'].includes(t.status)) {
      finished.push(t);
      if (S.cur && t.project_id === S.cur.id) refreshCur = true;
    }
    taskSeen[t.id] = t.status;
  });
  // 有任务到终态：产出计数变了，拉一次项目列表让左侧卡片数字跟上
  if (finished.length) {
    try {
      const projects = await api('/projects');
      if (seq !== taskReqSeq) return;
      S.projects = projects;
      // 筛选激活时同步刷新视图，保持左侧与筛选条件一致
      S.projectsView = S.projFilter
        ? await api('/projects?status=' + encodeURIComponent(S.projFilter))
        : S.projects;
      if (seq !== taskReqSeq) return;
      renderProjectList();
    } catch (e) { /* 下轮再补 */ }
  }
  syncSidebarTasks();
  finished.forEach((t) => {
    const label = `${t.project_name || '#' + t.project_id} · ${TASK_KIND[t.kind] || t.kind}`;
    if (t.status === 'done') toast(`${label} 完成：${t.message || ''}`, 'ok');
    else if (t.status === 'failed') toast(`${label} 失败：${t.message || ''}（左侧卡片可看详情并重试）`, 'err');
    else if (t.status === 'interrupted') toast(`${label} 已中断：${t.message || '服务重启导致任务中断'}，可在左侧卡片重试`, 'err');
  });
  if (refreshCur && S.cur && finished.some(t => t.project_id === S.cur.id)) {
    if (!hasUnsaved()) await openProject(S.cur.id);
    else toast('后台任务已结束。已保留表单修改，保存或放弃后可刷新产出。');
  }
  for (const t of finished) {
    if (t.status !== 'done') continue;
    if (['async-execute', 'query-verify', 'execute'].includes(t.kind)
        && S.cur && t.project_id === S.cur.id) {
      await showLatestRun(S.cur.id);
    }
    // 生成完成后的自动执行接力已下沉后端（generate/async 的 on_success），
    // 关掉页面也能接力；这里不再前端发起，避免重复执行。
  }
}

/* 执行结果落到「执行」页但不强行切页：用户可能正在别的项目里干活 */
async function showLatestRun(pid, rid = null) {
  if (S.cur?.id !== pid) return;
  const seq = ++resultSeq;
  try {
    if (!rid) rid = (await api(`/projects/${pid}/runs`))[0]?.id;
    if (!rid || seq !== resultSeq) return;
    const r = await api(`/runs/${rid}`);
    if (seq !== resultSeq || S.cur?.id !== pid || r.project_id !== pid) return;
    r.run_id = r.id;
    renderExec(r);
  } catch (e) {
    if (seq === resultSeq) $('execBody').textContent = `执行记录加载失败：${e.message}`;
  }
}

/* 失败/中断任务的一键重试：按原任务类型重新发起，不用回各页找按钮 */
window.retryTask = async (tid) => {
  const t = S.tasks.find((x) => x.id === tid);
  if (!t) { toast('找不到原任务，请刷新页面后重试', 'err'); return; }
  const pid = t.project_id;
  const genStage = {
    'async-all': 'all', pipeline: 'all', 'async-points': 'points', points: 'points',
    'async-cases': 'cases', cases: 'cases', 'async-sql': 'sql', sql: 'sql',
  }[t.kind];
  try {
    if (genStage) {
      if (hasUnsaved() && S.cur?.id === pid) return toast('请先处理未保存的来源修改', 'err');
      if (!await askConfirm({title:'确认重试生成', danger:true, text:`重试将按已保存的来源覆盖「${t.project_name || pid}」对应阶段的产出（含人工修改）。${genStage === 'all' ? '若已配置目标库，还会自动核查。' : ''}`, okText:'重试生成'})) return;
      return await launchGenerate(pid, genStage);
    } else if (['async-execute', 'execute'].includes(t.kind)) {
      if (S.cur?.id !== pid && !await openProject(pid)) return;
      switchTab('exec');
      $('execModeOnline').click();
      return await runExec();
    } else if (t.kind === 'query-verify') {
      await api(`/projects/${pid}/query-verify`, { method: 'POST', body: '{}' });
    } else {
      toast(`这类任务暂不支持一键重试（${TASK_KIND[t.kind] || t.kind}）`, 'err');
      return;
    }
    toast('已重新发起，进度在左侧任务列表看', 'ok');
    refreshTasks();
  } catch (e) { toast(e.message, 'err'); }
};

window.cancelTask = async (tid) => {
  const ok = await askConfirm({
    title: '取消任务',
    text: '排队中的任务直接移出队列；运行中的任务会跑完当前阶段，再丢弃未提交的结果（不会中途硬停）。\n已完成的阶段结果会保留。',
    okText: '取消任务', danger: true,
  });
  if (!ok) return;
  try {
    await api(`/tasks/${tid}/cancel`, { method: 'POST' });
    toast('已取消', 'ok');
    refreshTasks();
  } catch (e) {
    // 任务在确认框期间跑完了：409 不是错误，告诉用户"不用取消了"即可
    if (/已结束|终态|不存在/.test(e.message || '')) {
      toast('任务已结束，无需取消', 'ok');
      refreshTasks();
    } else {
      toast(e.message, 'err');
    }
  }
};

/* ---------------------------------------------------------------- 内置用例规则库 */
S.ruleFilter = { layer: '', q: '' };
let ruleCache = [];
let ruleQTimer = null;

async function loadRules() {
  const f = S.ruleFilter;
  try {
    const d = await api(`/case-rules?layer=${encodeURIComponent(f.layer)}&q=${encodeURIComponent(f.q)}`);
    ruleCache = d.rules;
    S.rulesLoaded = true;
    renderRules(d);
  } catch (e) {
    $('rulesBody').innerHTML = `<div class="notice warn">加载失败：${esc(e.message)}</div>`;
  }
}

function renderRules(d) {
  $('rlCount').textContent = `显示 ${d.rules.length} / ${d.total} 条 · 启用 ${d.enabled} 条`;
  const box = $('rulesBody');
  if (!d.rules.length) {
    box.innerHTML = `<div class="empty"><b>没有匹配的规则</b>换个层级或关键字，或点「导入 Excel」导入团队测试案例</div>`;
    return;
  }
  box.innerHTML = `<div class="tablewrap"><table><thead><tr>
    <th style="width:86px">层级</th><th>名称 / 字段</th><th>测试点 / 测试意图</th>
    <th style="width:110px">用例组</th><th style="width:56px">优先级</th>
    <th style="width:64px">状态</th><th style="width:120px">操作</th>
  </tr></thead><tbody>
  ${d.rules.map((r) => {
    const sub = r.expected || r.rule_desc || '';
    return `<tr>
    <td><span class="tag gray">${esc(r.layer_label)}</span></td>
    <td>${esc(r.name || '—')}
      <div class="mono muted" style="font-size:11px;margin-top:2px">${esc(r.field_cn || '')} ${esc(r.field_en || '')}</div>
    </td>
    <td>${esc(r.intent)}
      <div class="muted" style="font-size:11px;margin-top:2px">${r.checkpoint ? `测试点：${esc(r.checkpoint)} · ` : ''}${esc(sub.slice(0, 60))}${sub.length > 60 ? '…' : ''}</div>
    </td>
    <td><span class="tag gray">${esc(r.group_label)}</span></td>
    <td><span class="tag ${r.priority === 'P0' ? 'warn' : 'gray'}">${esc(r.priority)}</span></td>
    <td><button class="tag ${r.enabled ? 'pass' : 'gray'}" style="border:none;cursor:pointer"
      title="点击${r.enabled ? '停用' : '启用'}" onclick="toggleRule(${r.id})">${r.enabled ? '启用' : '停用'}</button></td>
    <td class="nowrap">
      <button class="btn btn-sm" onclick="editRule(${r.id})">查看/编辑</button>
      <button class="btn btn-sm btn-danger" onclick="delRule(${r.id})">删除</button>
    </td>
  </tr>`;
  }).join('')}
  </tbody></table></div>`;
}

function ruleBody(r, enabled) {
  return {
    layer: r.layer, checkpoint: r.checkpoint || '', name: r.name || '',
    field_cn: r.field_cn || '', field_en: r.field_en || '', intent: r.intent || '',
    description: r.description || '', expected: r.expected || '',
    sql_template: r.sql_template || '', rule_desc: r.rule_desc || '',
    prompt: r.prompt || '', enabled,
  };
}

window.toggleRule = async (id) => {
  const r = ruleCache.find((x) => x.id === id);
  if (!r) return;
  try {
    await api(`/case-rules/${id}`, {
      method: 'PUT', body: JSON.stringify(ruleBody(r, !r.enabled)),
    });
    await loadRules();
    toast(r.enabled ? '已停用，下次生成不再匹配这条规则' : '已启用', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

function openRuleForm(r) {
  openEditModal({
    title: r ? `规则 #${r.id}（${r.layer_label}）` : '新增规则',
    fields: [
      { key: 'layer', label: '层级', value: r ? r.layer : 'fdm',
        hint: 'fdm 模型层 / adm 集市层 / idm 指标层 / sil 接口层 / sdm 标准层 / migration 新老比对' },
      { key: 'checkpoint', label: '测试点', value: r ? r.checkpoint : '', hint: '对齐后的规则测试点名，如：字段空值率 / 金额校验 / 码值检查' },
      { key: 'name', label: '名称', value: r ? r.name : '', hint: '如：模型层 / 集市层' },
      { key: 'field_cn', label: '测试字段中文名', value: r ? r.field_cn : '' },
      { key: 'field_en', label: '测试字段英文名', value: r ? r.field_en : '' },
      { key: 'intent', label: '测试意图', value: r ? r.intent : '', hint: '必填，如：主键唯一' },
      { key: 'description', label: '测试描述', value: r ? r.description : '', multiline: true, rows: 3 },
      { key: 'expected', label: '预期结果', value: r ? r.expected : '', multiline: true, rows: 3 },
      { key: 'sql_template', label: '测试 SQL 模板', value: r ? r.sql_template : '',
        hint: '生成 SQL 时作为参考；占位符如 ${etl_date} 由模型按需求替换', multiline: true, rows: 8 },
      { key: 'rule_desc', label: '规则描述', value: r ? r.rule_desc : '', hint: '规则库原文', multiline: true, rows: 3 },
      { key: 'prompt', label: '提示词', value: r ? r.prompt : '', hint: '规则库原文提示词（标准层为空）', multiline: true, rows: 6 },
    ],
    onSave: async (v) => {
      if (!v.intent.trim()) { toast('测试意图不能为空', 'err'); return; }
      if (!['fdm', 'adm', 'idm', 'sil', 'sdm', 'migration'].includes(v.layer.trim())) {
        toast('层级只能是 fdm / adm / idm / sil / sdm / migration', 'err'); return;
      }
      const body = { ...v, layer: v.layer.trim(), enabled: r ? r.enabled : true };
      try {
        if (r) await api(`/case-rules/${r.id}`, { method: 'PUT', body: JSON.stringify(body) });
        else await api('/case-rules', { method: 'POST', body: JSON.stringify(body) });
        await loadRules();
        toast(r ? '规则已更新，下次生成生效' : '规则已新增，下次生成生效', 'ok');
      } catch (e) { toast(e.message, 'err'); }
    },
  });
}

window.editRule = (id) => {
  const r = ruleCache.find((x) => x.id === id);
  if (r) openRuleForm(r);
};

window.delRule = async (id) => {
  const r = ruleCache.find((x) => x.id === id);
  const ok = await askConfirm({
    title: '删除规则',
    text: `「${r ? r.intent : id}」\n\n删除后生成用例不再参考这条规则。内置种子只在规则库为空或旧版种子升级时重新灌入，删了不会自动回来。`,
    okText: '删除', danger: true,
  });
  if (!ok) return;
  try {
    await api(`/case-rules/${id}`, { method: 'DELETE' });
    await loadRules();
    toast('已删除', 'ok');
  } catch (e) { toast(e.message, 'err'); }
};

$('btnRuleAdd').onclick = () => openRuleForm(null);
$('btnRuleImport').onclick = () => $('ruleFile').click();
$('ruleFile').onchange = async () => {
  const f = $('ruleFile').files[0];
  $('ruleFile').value = '';
  if (!f) return;
  const fd = new FormData();
  fd.append('file', f);
  try {
    const r = await fetch('/api/case-rules/import', { method: 'POST', body: fd });
    const d = await r.json().catch(() => null);
    if (!r.ok || !d || !d.ok) {
      throw new Error((d && (d.message || d.detail)) || `导入失败（HTTP ${r.status}）`);
    }
    toast(d.message, 'ok');
    await loadRules();
  } catch (e) { toast(e.message, 'err'); }
};
$('rlLayer').onchange = () => { S.ruleFilter.layer = $('rlLayer').value; loadRules(); };
$('rlQ').addEventListener('input', () => {
  clearTimeout(ruleQTimer);
  ruleQTimer = setTimeout(() => { S.ruleFilter.q = $('rlQ').value; loadRules(); }, 300);
});

/* ---------------------------------------------------------------- 标准数据字典（全局） */
let stdDictQTimer = null;

async function refreshStdDictSummary() {
  try {
    const d = await api('/std-dict/summary');
    S.stdDictSummary = d;
    const st = $('navStdDictState');
    if (st) {
      st.textContent = d.loaded ? `${d.fields_total} 字段` : '未导入';
      st.title = d.loaded
        ? `${d.source || '标准字典'} · ${d.fields_total} 字段 / ${d.code_categories} 代码分类（${d.code_items_total} 项码值）`
        : '尚未导入标准数据字典';
    }
    const bar = $('stdDictSummaryBar');
    if (bar && d.loaded) {
      bar.innerHTML = `已导入：<b>${esc(d.source || '标准数据字典')}</b>（${esc(d.updated_at || '')}）· `
        + `字段 <b>${d.fields_total}</b> 条（含代码类 <b>${d.code_fields}</b> 条）· `
        + `代码分类 <b>${d.code_categories}</b> 个（码值明细 <b>${d.code_items_total}</b> 条）。`
        + ` SDM 标准层将按字段英文名自动对账，点击下方代码分类可查看全部码值与中文语义。`;
    }
  } catch (e) { /* 静默降级 */ }
}

async function loadStdDictFields() {
  const box = $('stdDictBody');
  if (!box) return;
  await refreshStdDictSummary();
  const q = ($('sdQ') ? $('sdQ').value : '').trim();
  const codeOnly = ($('sdCodeOnly') && $('sdCodeOnly').checked) ? 1 : 0;
  try {
    const d = await api(`/std-dict/fields?q=${encodeURIComponent(q)}&code_only=${codeOnly}&limit=100`);
    if ($('sdCount')) $('sdCount').textContent = `命中 ${d.total} 条（当前显示前 ${d.items.length} 条）`;
    if (!d.items.length) {
      box.innerHTML = `<div class="empty"><b>${S.stdDictSummary && S.stdDictSummary.loaded ? '未找到匹配字段' : '尚未导入标准数据字典'}</b>`
        + `${S.stdDictSummary && S.stdDictSummary.loaded ? '换个英文名、中文名或代码分类关键词试试' : '点击右上角「导入报送 Excel」上传《数据标准-数据字典报送.xlsx》'}</div>`;
      return;
    }
    const rows = d.items.map((r) => {
      // 不再拼内联 onclick：HTML 属性会先做一次实体解码，二次解码可闭合 JS 字符串造成 XSS。
      // 改用 data-* 属性 + 事件委托（见下方 box.onclick），esc 已转义 & < > " '。
      const catCell = r.code_category
        ? `<button type="button" class="btn btn-sm" data-std-cat="${esc(r.code_category)}">${esc(r.code_category)}（${r.code_count}）</button>`
        : '<span class="muted">—</span>';
      const lenTxt = r.length ? (r.precision && r.precision !== '0' ? `${r.length},${r.precision}` : r.length) : '—';
      return `<tr>
        <td class="mono"><b>${esc(r.eng_name)}</b>${r.eng_short && r.eng_short !== r.eng_name ? `<div class="muted small">${esc(r.eng_short)}</div>` : ''}</td>
        <td>${esc(r.cn_name || '—')}</td>
        <td>${esc(r.std_type || '—')}</td>
        <td>${esc(r.std_format || '—')}</td>
        <td class="mono">${esc(lenTxt)}</td>
        <td>${catCell}</td>
      </tr>`;
    }).join('');
    box.innerHTML = `<div class="tablewrap"><table><thead><tr>
      <th style="width:200px">字段英文名</th><th style="width:180px">标准中文名</th>
      <th style="width:90px">业务类型</th><th style="width:110px">逻辑类型</th>
      <th style="width:76px">长度</th><th>代码分类（点击查看码值语义）</th>
    </tr></thead><tbody>${rows}</tbody></table></div>`;
    box.onclick = (ev) => {
      const btn = ev.target && ev.target.closest ? ev.target.closest('[data-std-cat]') : null;
      if (btn) showStdDictCodes(btn.getAttribute('data-std-cat') || '');
    };
  } catch (e) {
    box.innerHTML = `<div class="empty"><b>加载失败</b>${esc(e.message)}</div>`;
  }
}

window.showStdDictCodes = async (category) => {
  const pane = $('stdDictCodes');
  if (!pane) return;
  pane.style.display = 'block';
  pane.innerHTML = `<div class="notice slim">正在加载代码表「${esc(category)}」…</div>`;
  try {
    const d = await api(`/std-dict/codes?category=${encodeURIComponent(category)}`);
    const items = d.items || [];
    if (!items.length) {
      pane.innerHTML = `<div class="notice slim">代码分类「<b>${esc(category)}</b>」在代码表中无取值（码值标准不存在）。`
        + ` <button type="button" class="btn btn-sm" onclick="$('stdDictCodes').style.display='none'">关闭</button></div>`;
      return;
    }
    const rows = items.slice(0, 300).map((it) => `<tr>
      <td class="mono">${esc(it.code_value)}</td>
      <td>${esc(it.code_name || '—')}</td>
      <td class="muted">${esc(it.code_definition || '—')}</td>
    </tr>`).join('');
    pane.innerHTML = `<div class="card" style="margin:0"><div class="card-hd">
      <h2 style="font-size:13px">代码表「${esc(category)}」（共 ${items.length} 项${items.length > 300 ? '，展示前 300 项' : ''}）</h2>
      <button type="button" class="btn btn-sm" onclick="$('stdDictCodes').style.display='none'">收起</button>
    </div><div class="tablewrap" style="max-height:260px;overflow:auto"><table>
      <thead><tr><th style="width:140px">代码取值</th><th style="width:220px">代码名称（语义）</th><th>代码定义</th></tr></thead>
      <tbody>${rows}</tbody>
    </table></div></div>`;
  } catch (e) {
    pane.innerHTML = `<div class="notice slim">加载失败：${esc(e.message)}</div>`;
  }
};

if ($('btnStdDictImport')) {
  $('btnStdDictImport').onclick = () => $('stdDictFile').click();
  $('stdDictFile').onchange = async () => {
    const f = $('stdDictFile').files[0];
    $('stdDictFile').value = '';
    if (!f) return;
    toast('正在解析并导入标准数据字典（大表约需数秒）…', 'ok');
    const fd = new FormData();
    fd.append('file', f);
    try {
      const r = await fetch('/api/std-dict/import', { method: 'POST', body: fd });
      const d = await r.json().catch(() => null);
      if (!r.ok || !d || !d.ok) {
        throw new Error((d && (d.message || d.detail)) || `导入失败（HTTP ${r.status}）`);
      }
      toast(`导入完成：${d.fields_imported} 字段 / ${d.code_categories} 代码分类（${d.code_items_imported} 项码值）`, 'ok');
      S.audit = null;
      await loadStdDictFields();
    } catch (e) { toast(e.message, 'err'); }
  };
}
if ($('btnStdDictClear')) {
  $('btnStdDictClear').onclick = async () => {
    const ok = await askConfirm({
      title: '清空标准数据字典',
      text: '清空全局标准数据字典与代码表？清空后可随时重新上传报送表。',
      okText: '清空', danger: true,
    });
    if (!ok) return;
    try {
      await api('/std-dict', { method: 'DELETE' });
      toast('已清空标准数据字典', 'ok');
      if ($('stdDictCodes')) $('stdDictCodes').style.display = 'none';
      S.audit = null;
      await loadStdDictFields();
    } catch (e) { toast(e.message, 'err'); }
  };
}
if ($('sdCodeOnly')) $('sdCodeOnly').onchange = () => loadStdDictFields();
if ($('sdQ')) {
  $('sdQ').addEventListener('input', () => {
    clearTimeout(stdDictQTimer);
    stdDictQTimer = setTimeout(() => loadStdDictFields(), 280);
  });
}

/* ---------------------------------------------------------------- 平台接入（取任务接口 + 查数连接） / 即席查询 */
/* 查数下线原因：接口文档没有代跑只读 SQL 的能力，查数链整体置灰待接口补充。
   后端 /platform/conn 与查数端点保留休眠，接口补充后可复活。 */
const QUERY_OFF_REASON = '查数已下线：平台接口未提供代跑只读 SQL，待接口补充后恢复';

/* 平台接口配置是全局的：boot 拉一次、保存后刷新，导航 chip 常显状态。 */
async function refreshPlatform() {
  try {
    S.platformApi = await api('/platform/api');
  } catch (e) {
    S.platformApi = { configured: false };
  }
  S.platformApiConfigured = !!S.platformApi.configured;
  updatePlatformChip();
  syncQVerify();
}

function updatePlatformChip() {
  const el = $('navPlatformState');
  if (!el) return;
  // 取任务走接口：导航状态以接口配置为准；查数库连接在弹窗里单独自解释
  const on = S.platformApiConfigured;
  el.textContent = on ? '接口已配置' : '接口未配置';
  el.classList.toggle('warn', !on);
  el.classList.toggle('ok', on);
  const item = $('navPlatform');
  if (item) {
    item.classList.toggle('warn', !on);
    item.classList.toggle('ok', on);
    item.title = on
      ? `平台接入：取任务接口 ${S.platformApi.desc || ''}。点击修改`
      : '还未配置平台取任务接口。点击配置';
  }
}

/* 查数验证整体下线：置灰必须带原因，不留"看起来能用"的假入口 */
function syncQVerify() {
  const btn = $('btnQVerify');
  if (!btn) return;
  btn.disabled = true;
  btn.title = QUERY_OFF_REASON;
  const q = $('btnQuery');
  if (q) { q.disabled = true; q.title = QUERY_OFF_REASON; }
  const ta = $('qSql');
  if (ta) { ta.disabled = true; ta.title = QUERY_OFF_REASON; }
}

function openQCfg() {
  $('qdbEncState').textContent = S.meta?.llm?.key_encryption ? 'AES 加密' : '当前环境未加密';
  const a = S.platformApi || {};
  $('apiBase').value = a.base_url || '';
  $('apiCorpo').value = a.corpo_id || '';
  $('apiLogin').value = '';
  $('apiLogin').placeholder = a.login_code_set ? '已保存，留空不修改' : '未设置（接口若需登录code再填）';
  $('apiEnv').value = a.tst_env || 'sit';
  $('apiSysType').value = a.system_type || '02';
  $('apiDialect').innerHTML = (S.meta?.dialects || [])
    .map((d) => `<option value="${esc(d.code)}">${esc(d.label)}</option>`).join('');
  $('apiDialect').value = a.default_dialect || 'oracle';
  $('apiVerify').checked = a.verify_tls !== false;
  $('apiTestOut').innerHTML = '';
  $('qdbModal').classList.add('show');
  $('apiBase').focus();
}
function closeQCfg() { $('qdbModal').classList.remove('show'); }

$('btnQdbClose').onclick = closeQCfg;
$('qdbModal').onclick = (e) => { if (e.target === $('qdbModal')) closeQCfg(); }

/* 取任务接口配置：全局单区保存；查数库连接区已随查数下线撤除 */
function apiPayload() {
  return {
    base_url: $('apiBase').value.trim(),
    corpo_id: $('apiCorpo').value.trim(),
    tst_env: $('apiEnv').value,
    system_type: $('apiSysType').value,
    default_dialect: $('apiDialect').value,
    verify_tls: $('apiVerify').checked,
    login_code: $('apiLogin').value ? $('apiLogin').value : null,
  };
}

$('btnApiSave').onclick = async (e) => {
  const body = apiPayload();
  if (!body.base_url) { toast('请填写接口地址（如 http://host:port）', 'err'); return; }
  const btn = e.currentTarget;
  busy(btn, true, '保存中');
  try {
    await api('/platform/api', { method: 'PUT', body: JSON.stringify(body) });
    await refreshPlatform();
    // 一键闭环：保存即关弹窗、拉清单回显，省掉"关弹窗→点平台任务"两步
    closeQCfg();
    $('platformGroup').hidden = false;
    loadSourceTasks();
    syncNavActive();
    toast('取任务接口已保存，正在拉取任务清单', 'ok');
  } catch (err) { toast(err.message, 'err'); }
  finally { busy(btn, false); }
};

$('btnApiTest').onclick = async (e) => {
  if (!$('apiBase').value.trim()) { toast('请填写接口地址后再试连', 'err'); return; }
  const btn = e.currentTarget;
  busy(btn, true, '试连中');
  $('apiTestOut').innerHTML = '';
  try {
    const r = await api('/platform/api/test', { method: 'POST', body: JSON.stringify(apiPayload()) });
    $('apiTestOut').innerHTML = r.ok
      ? `<div class="notice" style="border-left-color:var(--pass);background:var(--pass-soft)">
           <b>接口连通</b><br>${esc(r.message || '')}</div>`
      : `<div class="notice warn"><b>连不上</b><br>${esc(r.message || '')}</div>`;
  } catch (err) {
    $('apiTestOut').innerHTML = `<div class="notice warn"><b>连不上</b><br>${esc(err.message)}</div>`;
  } finally { busy(btn, false); }
};

async function runQuery() {
  // 查数下线期间直接拒绝；下方实现休眠保留，待接口补充代跑只读 SQL 后复活
  toast(QUERY_OFF_REASON, 'err'); return;
  if (!S.cur) { toast('请先选择项目', 'err'); return; }
  const sql = $('qSql').value.trim();
  if (!sql) { toast('请先填写查询 SQL', 'err'); return; }
  const btn = $('btnQuery');
  busy(btn, true, '查询中');
  const out = $('queryOut');
  try {
    const r = await api(`/projects/${S.cur.id}/query`, {
      method: 'POST', body: JSON.stringify({ sql }),
    });
    out.innerHTML = `
      ${r.truncated ? `<div class="notice warn" style="margin-bottom:8px">
        结果超过 ${r.limit} 行，只显示前 ${r.limit} 行。加 WHERE 或聚合缩小范围。</div>` : ''}
      <div class="muted small" style="margin-bottom:6px">
        ${r.row_count} 行 · <span class="mono">${esc(r.dsn_masked || '')}</span></div>
      <div class="tablewrap"><table>
        <thead><tr>${r.columns.map((c) => `<th>${esc(c)}</th>`).join('')}</tr></thead>
        <tbody>${r.rows.map((row) => `<tr>${row.map((v) => `<td class="mono">${esc(v)}</td>`).join('')}</tr>`).join('')}</tbody>
      </table></div>`;
  } catch (e) {
    out.innerHTML = `<div class="notice warn"><b>查询未完成</b><br>${esc(e.message)}</div>`;
  } finally { busy(btn, false); }
}
$('btnQuery').onclick = runQuery;

$('btnQVerify').onclick = async () => {
  if (!S.cur) return;
  const ok = await askConfirm({
    title: '查数验证',
    text: `用查数库连接跑「${S.cur.name}」的全部断言 SQL。\n\n只读执行、强制回滚，结果生成报告（触发方式标为「查数验证」）。\n任务在后台跑，进度在左侧任务列表看。`,
    okText: '发起验证',
  });
  if (!ok) return;
  const btn = $('btnQVerify');
  busy(btn, true, '发起中');
  try {
    const r = await api(`/projects/${S.cur.id}/query-verify`, { method: 'POST', body: '{}' });
    toast(r.message || '查数验证已加入左侧任务列表', 'ok');
    refreshTasks();
  } catch (e) { toast(e.message, 'err'); }
  finally { busy(btn, false); syncQVerify(); }
};

/* ---------------------------------------------------------------- 拉取平台任务（统一清单） */
function hidePlatformGroup() {
  $('platformGroup').hidden = true;
  S.platformTasks = null;
  renderProjectList();
  syncNavActive();   // 收起工具条即回到默认工作区，高亮跟着清除
}

function syncPgCount() {
  const tasks = S.platformTasks || [];
  const localTids = new Set(S.projects.map((p) => p.source_task_id).filter(Boolean));
  const pending = tasks.filter((t) => !localTids.has(t.TASK_ID) && !(t.existing || []).length).length;
  $('pgCount').textContent = `${pending} 条待拉取 / 共 ${tasks.length} 条`;
  // 没有待拉取任务时，拉取选项和说明就是纯占位（约 70px）：只留计数行，
  // 把左侧高度还给项目清单；刷新后出现新任务会自动展开
  const idle = pending === 0;
  document.querySelectorAll('#platformGroup .pg-opts, #platformGroup .pg-tip')
    .forEach((el) => { el.hidden = idle; });
}

async function loadSourceTasks() {
  $('pgCount').textContent = '正在查询平台测试管理接口…';
  try {
    const r = await api('/platform/tasks');
    S.platformTasks = r.tasks || [];
    $('pgCount').title = (r.source_desc || '')
      + (r.truncated ? ` · 任务超过 200 条（共 ${r.total || '?'}），只显示前 200 条` : '');
    syncPgCount();
    renderProjectList();
    if (!S.platformTasks.length) toast('接口返回 0 条任务', 'err');
  } catch (e) {
    $('pgCount').textContent = '查询失败，点「刷新」重试';
    toast(`拉取任务清单失败：${e.message}`, 'err');
  }
}

async function pullTask(taskId, btn) {
  const rehearsal = $('pullRehearsal').checked;
  const autoGen = $('pullAutoGen').checked;
  busy(btn, true, '建项目中');
  try {
    const r = await api('/platform/pull-task', {
      method: 'POST',
      body: JSON.stringify({ task_id: taskId, is_rehearsal: rehearsal,
                             allow_duplicate: false }),
    });
    toast(r.message || `已据任务 ${taskId} 建项目`, 'ok');
    // 任务已落成项目：清单里它由项目卡代表，未拉取卡自动消失
    await loadProjects(r.project_id);
    syncPgCount();
    if (autoGen && !r.requirements_available) {
      toast('项目已创建；接口没有需求原文，已跳过自动生成。请先补充需求再生成', 'err');
      return;
    }
    // 勾选了"自动一键生成"就直接接力，省得再点一次顶栏按钮
    if (autoGen) {
      try {
        await launchGenerate(r.project_id, 'all');
      } catch (e) { toast(e.message, 'err'); }
    }
  } catch (e) {
    if (/已建过/.test(e.message)) {
      // 清单是旧的：这条任务刚被建过项目。按约定直接打开最新一个，不再弹确认
      toast(`任务 ${taskId} 已建过项目，为你打开最新一个`, 'ok');
      try {
        const r = await api('/platform/tasks');
        S.platformTasks = r.tasks || [];
        const t = S.platformTasks.find((x) => x.TASK_ID === taskId);
        const ex = (t && t.existing) || [];
        if (ex.length) await loadProjects(ex[0].id);
        syncPgCount();
        renderProjectList();
      } catch (_) { /* 重查失败保留旧清单，项目卡仍可用 */ }
      return;
    }
    toast(e.message, 'err');
  }
  finally { busy(btn, false); }
}

/* 等后台任务到终态：自动执行接力必须等生成真正完成，不能抢跑半套 SQL */
async function waitTaskDone(tid, timeoutMs = 15 * 60 * 1000) {
  const t0 = Date.now();
  for (;;) {
    const t = await api(`/tasks/${tid}`);
    if (t.status !== 'queued' && t.status !== 'running') return t;
    if (Date.now() - t0 > timeoutMs) {
      throw new Error('等待生成完成超时（15 分钟），请到任务页查看后手动执行');
    }
    await new Promise((res) => setTimeout(res, 2000));
  }
}

function syncAutoExec() {
  const ex = $('pullAutoExec');
  ex.disabled = true;
  ex.checked = false;
  ex.title = '平台接口暂不支持代跑只读 SQL';
}
$('pullAutoGen').onchange = syncAutoExec;

$('btnTaskRetry').onclick = () => refreshTasks();

$('pgRefresh').onclick = loadSourceTasks;
$('pgClose').onclick = hidePlatformGroup;
$('projStatusFilter').onchange = onProjFilterChange;

/* ---------------------------------------------------------------- 弹窗无障碍
   各弹窗的打开/关闭散在各自的按钮绑定里，这里不重写它们，
   只监听遮罩的 show 类变化，统一补：焦点进弹窗、Tab 圈定、关闭还焦点。
   嵌套弹窗（editModal 上再弹 cfModal）只有最上层圈定 Tab。 */
function setupModalA11y() {
  const masks = Array.from(document.querySelectorAll('.modal-mask'));
  // Safari 点按钮不落焦点，打开前 activeElement 常是 body：
  // 记下最近点过的触发按钮，关闭时把焦点还给它，而不是留在已隐藏的弹窗里
  let lastTrigger = null;
  document.addEventListener('click', (e) => {
    // 弹窗内部的按钮（含关闭按钮）不算触发者，只记弹窗外的
    if (e.target.closest && e.target.closest('.modal-mask')) return;
    const b = e.target.closest && e.target.closest('button, a, [role="button"]');
    if (b) lastTrigger = b;
  }, true);
  const topMask = () => masks
    .filter((m) => m.classList.contains('show'))
    .sort((a, b) => (+getComputedStyle(a).zIndex || 0) - (+getComputedStyle(b).zIndex || 0))
    .pop() || null;
  masks.forEach((mask) => {
    const modal = mask.querySelector('.modal');
    if (!modal) return;
    let prev = null;
    const focusables = () => Array.from(modal.querySelectorAll(
      'button, [href], input, select, textarea, [tabindex]:not([tabindex="-1"])'))
      .filter((el) => !el.disabled && el.offsetParent !== null);
    const onKey = (e) => {
      if (e.key !== 'Tab' || topMask() !== mask) return;
      const els = focusables();
      if (!els.length) return;
      const first = els[0], last = els[els.length - 1];
      if (!modal.contains(document.activeElement)) { e.preventDefault(); first.focus(); }
      else if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    };
    new MutationObserver(() => {
      const shown = mask.classList.contains('show');
      if (shown && !prev) {
        prev = document.activeElement;
        document.addEventListener('keydown', onKey, true);
        // cfModal / editModal 自己会聚焦；只有焦点还在弹窗外时才兜底
        setTimeout(() => {
          if (mask.classList.contains('show') && !modal.contains(document.activeElement)) {
            const f = focusables();
            if (f.length) f[0].focus();
          }
        }, 0);
      } else if (!shown && prev) {
        document.removeEventListener('keydown', onKey, true);
        const back = (prev !== document.body && document.contains(prev)) ? prev : lastTrigger;
        if (back && back.focus && document.contains(back)) back.focus();
        else if (modal.contains(document.activeElement)) document.activeElement.blur();
        prev = null;
      }
    }).observe(mask, { attributes: true, attributeFilter: ['class'] });
  });
}

/* ---------------------------------------------------------------- 全局导航
   分组式侧边栏：任务（平台任务 / 批量执行与报告）+ 配置
   （模型 / 任务来源库 / 目标库 / 规则库）。左侧清单统一按需求分组，
   平台任务与项目卡合并，「平台任务」是取任务入口：点它查连接1刷新清单。
   当前项高亮优先级：配置弹窗 > 规则库页 > 平台任务（工具条展开）；
   默认工作区（左侧清单 + 产出页）不是导航目的地，无匹配时不高亮任何项，
   不另设「项目工作台」入口——工作区就是底canvas，再放一个入口是冗余。
   规则库是全局库，只留导航一个入口，不再混进项目页签造成"项目级规则"的歧义。 */
function syncNavActive() {
  const modalNav = [
    ['llmModal', 'navLlm'], ['qdbModal', 'navPlatform'],
    ['dbModal', 'navDb'], ['batchModal', 'navBatch'],
  ];
  let activeId = null;
  for (const [mask, nav] of modalNav) {
    if ($(mask).classList.contains('show')) { activeId = nav; break; }
  }
  if (!activeId) {
    // 高亮必须反映当前所处位置：浏览本地项目时不再无条件挂在「平台任务」上；
    // 工作区无对应导航项，保持全不高亮（宁可不亮，不可亮错）
    if ($('panel-rules').classList.contains('active')) activeId = 'navRules';
    else if ($('panel-stddict') && $('panel-stddict').classList.contains('active')) activeId = 'navStdDict';
    else if (!$('platformGroup').hidden) activeId = 'navPull';
  }
  document.querySelectorAll('.gnav-item').forEach((b) => {
    b.classList.toggle('active', b.id === activeId);
  });
}

(function setupGnav() {
  const gnav = $('gnav');
  if (!gnav) return;
  const KEY = 'dg.gnavCollapsed';
  const setCollapsed = (v) => {
    gnav.classList.toggle('collapsed', v);
    const btn = $('gnavCollapse');
    btn.textContent = v ? '›' : '‹';
    btn.title = v ? '展开导航' : '收起导航';
    btn.setAttribute('aria-label', btn.title);
    try { localStorage.setItem(KEY, v ? '1' : '0'); } catch (e) { /* 隐私模式忽略 */ }
  };
  $('gnavCollapse').onclick = () => setCollapsed(!gnav.classList.contains('collapsed'));
  try { if (localStorage.getItem(KEY) === '1') setCollapsed(true); } catch (e) { /* ignore */ }

  // 导航项 → 既有动作（不重写业务逻辑，只做入口归并）
  $('navLlm').onclick = openLlm;
  $('navPlatform').onclick = openQCfg;
  $('navDb').onclick = openDbCfg;
  $('navRules').onclick = () => switchTab('rules');
  if ($('navStdDict')) $('navStdDict').onclick = () => switchTab('stddict');
  $('navPull').onclick = () => {
    if ($('panel-rules').classList.contains('active')
        || ($('panel-stddict') && $('panel-stddict').classList.contains('active'))) switchTab('input');
    // 没配平台连接时落到配置弹窗；本地项目清单照常显示，不阻塞手工兜底
    if (!S.platformApiConfigured) {
      toast('先配置平台取任务接口（全局），保存后再拉任务', 'err');
      openQCfg();
      return;
    }
    $('platformGroup').hidden = false;
    // 窄屏项目栏是抽屉：拉任务后自动展开，否则任务卡建在看不见的地方
    if (matchMedia('(max-width: 600px)').matches) setDrawer(true);
    loadSourceTasks();
    syncNavActive();
  };
  // 批量查数依赖查数链：整体下线期间入口置灰带原因，不留假入口
  $('navBatch').disabled = true;
  $('navBatch').title = QUERY_OFF_REASON;
  $('navBatch').onclick = () => { toast(QUERY_OFF_REASON, 'err'); };

  // 弹窗开合会改变当前项：监听属性变化统一同步，
  // 不去逐个改写各弹窗的 open/close（散且易漏）
  const obs = new MutationObserver(syncNavActive);
  ['llmModal', 'qdbModal', 'dbModal', 'batchModal'].forEach((id) => {
    obs.observe($(id), { attributes: true, attributeFilter: ['class'] });
  });
  syncNavActive();
})();

setupModalA11y();
boot();
