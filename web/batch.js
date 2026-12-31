/* 批量查数验证与报告界面。依赖 app.js 提供的共享页面状态和基础函数。 */

/* ---------------------------------------------------------------- 批量报告 */
/* ---------------------------------------------------------------- 批量执行与报告 */
function closeBatch() { $('batchModal').classList.remove('show'); }

let batchCandidates = [];
const MAX_BATCH_PROJECTS = 20;
let batchInProgress = false;

function batchChecked() {
  return [...document.querySelectorAll('#batchList input[data-bpid]:checked')]
    .map((i) => Number(i.getAttribute('data-bpid')));
}

function updateBatchGo() {
  const n = batchChecked().length;
  $('btnBatchGo').disabled = n < 2 || batchInProgress;
  const rehearsalCount = batchCandidates.filter((p) =>
    p.is_rehearsal && batchChecked().includes(p.id)).length;
  $('batchHint').textContent = n < 2
    ? `至少选 2 个任务（已选 ${n}），最多 ${MAX_BATCH_PROJECTS} 个`
    : `已选 ${n}/${MAX_BATCH_PROJECTS} 个，将发起只读回滚核查${rehearsalCount ? `；含 ${rehearsalCount} 个演练项目` : ''}`;
  // 组全选框跟随子项：全选/半选/不选三态
  document.querySelectorAll('#batchList input[data-bgroup]').forEach((g) => {
    const kids = [...document.querySelectorAll(`#batchList input[data-bgrp="${g.dataset.bgroup}"]`)];
    const on = kids.filter((k) => k.checked).length;
    g.checked = on === kids.length && kids.length > 0;
    g.indeterminate = on > 0 && on < kids.length;
  });
}

async function loadBatchCandidates() {
  const box = $('batchList');
  box.innerHTML = '<div class="muted">正在加载项目清单…</div>';
  try {
    const list = await api('/reports/batch/candidates?all=1');
    batchCandidates = list;
    if (!list.length) {
      box.innerHTML = '<div class="notice warn">还没有项目。先到左侧「平台任务」拉取任务建项目，或手工添加。</div>';
      updateBatchGo();
      return;
    }
    const groups = new Map();
    list.forEach((p) => {
      const parsed = p.source_task_id ? parseReqName(p.name) : null;
      const g = p.source_task_id ? (parsed ? parsed.group : '未分组') : '手工项目';
      if (!groups.has(g)) groups.set(g, []);
      groups.get(g).push(p);
    });
    const ordered = [...groups.entries()].sort((a, b) =>
      a[0] === '手工项目' ? 1 : b[0] === '手工项目' ? -1 : 0);
    box.innerHTML = ordered.map(([g, ps], gi) => `
      <div class="bg-group">
        <label class="bg-hd">
          <input type="checkbox" data-bgroup="${gi}" style="width:auto" aria-label="全选 ${esc(g)}">
          <b>${esc(g)}</b><span class="muted">${ps.length} 个任务</span>
        </label>
        <div class="tablewrap"><table><thead><tr>
          <th style="width:36px"></th><th>任务</th><th>研发人员</th><th>来源任务</th>
          <th>最新执行</th><th>通过/总数</th><th>备注</th></tr></thead>
          <tbody>${ps.map((p) => {
            const parsed = p.source_task_id ? parseReqName(p.name) : null;
            return `<tr>
            <td><input type="checkbox" data-bpid="${p.id}" data-bgrp="${gi}" style="width:auto"
                 aria-label="选择任务 ${esc(p.name)}"></td>
            <td>${esc(parsed ? parsed.task : p.name)}${p.is_rehearsal ? ' <span class="tag warn">演练</span>' : ''}</td>
            <td>${esc(p.developer)}</td>
            <td class="mono">${esc(p.source_task_id || '—')}</td>
            <td class="mono">${p.run_id ? `${esc(p.started_at)} · R${String(p.run_id).padStart(6, '0')}` : '<span class="muted">未执行</span>'}</td>
            <td class="mono">${p.run_id ? `${p.passed}/${p.total}` : '—'}</td>
            <td class="muted">${p.is_demo ? '演示库执行' : ''}</td>
          </tr>`; }).join('')}</tbody></table></div>
      </div>`).join('');
    box.querySelectorAll('input[data-bpid]').forEach((i) => {
      i.onchange = () => {
        if (i.checked && batchChecked().length > MAX_BATCH_PROJECTS) {
          i.checked = false;
          toast(`单次最多选择 ${MAX_BATCH_PROJECTS} 个项目`, 'err');
        }
        updateBatchGo();
      };
    });
    box.querySelectorAll('input[data-bgroup]').forEach((g) => {
      g.onchange = () => {
        const kids = [...document.querySelectorAll(`#batchList input[data-bgrp="${g.dataset.bgroup}"]`)];
        let remaining = MAX_BATCH_PROJECTS - batchChecked().length;
        kids.forEach((k) => {
          if (!g.checked) k.checked = false;
          else if (k.checked) return;
          else if (remaining > 0) { k.checked = true; remaining -= 1; }
        });
        if (g.checked && remaining === 0 && kids.some((k) => !k.checked)) {
          toast(`单次最多选择 ${MAX_BATCH_PROJECTS} 个项目`, 'err');
        }
        updateBatchGo();
      };
    });
    updateBatchGo();
  } catch (e) {
    box.innerHTML = `<div class="notice warn"><b>加载失败</b><br>${esc(e.message)}</div>`;
  }
}

function batchProgressHTML(state) {
  return `<div class="tablewrap"><table><thead><tr>
    <th>任务</th><th>状态</th><th>说明</th></tr></thead><tbody>
    ${[...state.entries()].map(([pid, s]) => {
      const p = batchCandidates.find((x) => x.id === pid);
      const [label, cls] = TASK_STATUS[s.status] || [s.status, 'gray'];
      return `<tr><td>${esc(p ? p.name : `#${pid}`)}</td>
        <td><span class="tag ${cls}">${esc(label)}</span></td>
        <td class="muted">${esc(s.msg || '')}</td></tr>`;
    }).join('')}</tbody></table></div>`;
}

async function goBatch() {
  const btn = $('btnBatchGo');
  const ids = batchChecked();
  if (ids.length < 2) return;
  if (ids.length > MAX_BATCH_PROJECTS) {
    toast(`单次最多选择 ${MAX_BATCH_PROJECTS} 个项目`, 'err');
    return;
  }
  if (!S.platformConfigured) {
    toast('请先在左侧「平台接入」中完成配置', 'err');
    return;
  }
  const rehearsalCount = batchCandidates.filter((p) =>
    p.is_rehearsal && ids.includes(p.id)).length;
  if (rehearsalCount && !await askConfirm({
    title: '确认执行演练项目',
    text: `本次选择包含 ${rehearsalCount} 个演练项目。演练数据不能作为真实系统验收依据，是否继续？`,
    okText: '继续执行', danger: true,
  })) return;
  batchInProgress = true;
  busy(btn, true, '执行中');
  updateBatchGo();
  const out = $('batchOut');
  const state = new Map();
  const fired = [];
  try {
    // 逐项目发起查数验证：项目锁互不干扰，任务级并发由后端调度
    for (const pid of ids) {
      try {
        const r = await api(`/projects/${pid}/query-verify`, { method: 'POST', body: '{}' });
        fired.push({ pid, tid: r.task_id });
        state.set(pid, { status: 'queued', msg: '已入队' });
      } catch (e) { state.set(pid, { status: 'failed', msg: e.message }); }
    }
    out.innerHTML = batchProgressHTML(state);
    refreshTasks();
    await Promise.all(fired.map(async ({ pid, tid }) => {
      try {
        const t = await waitTaskDone(tid);
        state.set(pid, { status: t.status, msg: t.message || '' });
      } catch (e) { state.set(pid, { status: 'failed', msg: e.message }); }
      out.innerHTML = batchProgressHTML(state);
    }));
    refreshTasks();
    loadProjects();   // 刷新左侧「x/y 已测」与最近执行标签
    const okIds = fired.filter((f) => state.get(f.pid).status === 'done').map((f) => f.pid);
    const skipped = ids.length - okIds.length;
    if (okIds.length >= 2) {
      const r = await api('/reports/batch', {
        method: 'POST', body: JSON.stringify({ project_ids: okIds }),
      });
      out.innerHTML = batchProgressHTML(state)
        + `<div class="notice" style="margin-top:10px"><b>批量报告已生成</b>（${okIds.length} 个任务${skipped ? `，${skipped} 个失败已跳过` : ''}）<br>
        <a href="${r.html}" target="_blank" rel="noopener">查看 HTML 报告</a>
        ${r.xlsx ? ` · <a href="${r.xlsx}">下载 Excel</a>` : '（Excel 生成失败，见服务日志）'}</div>`;
      toast(`批量报告已生成（${okIds.length} 个任务）`, 'ok');
    } else {
      out.innerHTML = batchProgressHTML(state);
      toast(`已完成 ${okIds.length} 个，不足 2 个无法出批量报告；失败任务可在左侧卡片重试`, 'err');
    }
  } catch (e) { toast(e.message, 'err'); }
  finally {
    batchInProgress = false;
    busy(btn, false);
    updateBatchGo();
  }
}

$('btnBatchGo').onclick = goBatch;
$('btnBatchClose').onclick = closeBatch;
$('btnBatchCancel').onclick = closeBatch;
$('batchModal').onclick = (e) => { if (e.target === $('batchModal')) closeBatch(); };

